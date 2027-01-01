#!/usr/bin/env bash
# MyPortal backup check for Proxmox. On Proxmox VE it reads which virtual machines and containers this node's
# scheduled backup jobs cover and how each one's last backup ended. On Proxmox Backup Server it reads the sync,
# verify and garbage collection jobs and the backups received. It prints them on one line for MyPortal and
# changes nothing. Perl comes with both.
export LC_ALL=C
echo "Checking the backups on this Proxmox host."
perl - <<'PERL'
use strict;
use warnings;
use Digest::SHA;
use Encode qw(decode);
use File::Temp qw(tempfile);
use IO::Compress::Gzip qw(gzip);
use JSON::PP;
use MIME::Base64 qw(encode_base64);
use POSIX qw(mktime strftime);
use Sys::Hostname;

my $LOOK_BACK = 35 * 86400;
# A guest that has moved to another node can't be asked about an older backup here.
my $RECENT = 2 * 86400;
my $now = time();
(my $node = hostname()) =~ s/\..*//;
my (@problems, @entries, @products);
my $lists_all = 1;

sub run_json {
    my @command = @_;
    my ($log, $log_path) = tempfile(UNLINK => 1);
    my $pid = open(my $out, '-|') // die "$command[0] could not be started: $!\n";
    if (!$pid) {
        open(STDERR, '>&', $log);
        alarm(120);
        exec(@command) or exit(127);
    }
    my $json = do { local $/; <$out> };
    close($out);
    if ($?) {
        open(my $in, '<', $log_path);
        my ($error) = grep { /\S/ } <$in>;
        chomp($error //= 'no answer');
        die "$error\n";
    }
    return decode_json($json);
}

sub pvesh { my ($path, @args) = @_; return run_json('pvesh', 'get', $path, '--output-format', 'json', @args) }
sub pbs { my ($path, @args) = @_; return run_json('proxmox-backup-debug', 'api', 'get', $path, '--output-format', 'json', @args) }

sub utc { return strftime('%Y-%m-%dT%H:%M:%SZ', gmtime($_[0])) }
sub yes { return $_[0] ? JSON::PP::true : JSON::PP::false }
sub words { my ($text) = @_; $text =~ s/\s+/ /g; $text =~ s/^ | $//g; return substr($text, 0, 300) }

sub list_some {
    my @items = @_;
    my $more = @items - 10;
    return join(', ', @items > 10 ? @items[0 .. 9] : @items) . ($more > 0 ? " and $more more" : '');
}

# Log times are in the host's time zone.
sub log_time {
    my ($text) = @_;
    my ($y, $m, $d, $h, $min, $s) = $text =~ /^(\d{4})-(\d\d)-(\d\d) (\d\d):(\d\d):(\d\d)/ or return undef;
    return mktime($s, $min, $h, $d, $m - 1, $y - 1900, 0, 0, -1);
}

# What one task's log says: the command it ran, and how each guest's backup ended.
sub read_log {
    my ($upid) = @_;
    my $log = { results => {} };
    return $log if $upid !~ /^UPID:[^\/\s]+$/;
    my ($path) = grep { -f } map { "$_/$upid" } glob('/var/log/pve/tasks/?');
    return $log if !$path || !open(my $in, '<', $path);
    my ($current, $last, $snapshot, @warnings);
    while (my $line = <$in>) {
        $line = decode('UTF-8', $line);
        $line =~ s/[\r\n]+$//;
        if ($line =~ /^INFO: starting new backup job: vzdump\s*(.*)/) {
            $log->{command} = $1;
        } elsif ($line =~ /^INFO: Starting Backup of VM (\d+) /) {
            ($current, $last, $snapshot, @warnings) = (int($1), undef, undef);
        } elsif ($line =~ /^INFO: creating Proxmox Backup Server archive '((?:vm|ct)\/\d+\/[\dTZ:-]+)'/) {
            $snapshot = $1;
        } elsif ($line =~ /^INFO: Finished Backup of VM (\d+)\b/) {
            $last = $log->{results}{ int($1) } = @warnings
                ? { result => 'warning', detail => "Finished with a warning: " . words($warnings[0]) } : { result => 'success' };
            $last->{snapshot} = $snapshot;
            $current = undef;
        } elsif ($line =~ /^ERROR: Backup of VM (\d+) failed - (.*)/) {
            $last = $log->{results}{ int($1) } = { result => 'failed', detail => words($2) };
            $current = undef;
        } elsif ($line =~ /^INFO: (?:Backup finished|Failed) at (.*)/) {
            $last->{ended} = log_time($1) if $last;
            $last = undef;
        } elsif (defined($current) && $line =~ /^WARN(?:ING)?: (.*\S)/) {
            push @warnings, $1;
        } elsif ($line =~ /^ERROR: Backup job failed - (.*)/) {
            $log->{error} = words($1);
        }
    }
    $log->{current} = $current;
    return $log;
}

sub check {
    # The same on every node of a cluster, and unchanged when a host creates one.
    my $identity = eval { Digest::SHA->new(256)->addfile('/etc/pve/pve-root-ca.pem')->hexdigest }
        or die "the cluster's certificate could not be read\n";

    my %guests = map { int($_->{vmid}) => $_ } grep { defined($_->{vmid}) } @{ pvesh('/cluster/resources', '--type', 'vm') };
    my %named;
    $named{ lc($_->{name} // '') }++ for values %guests;
    my $title = sub {
        my $name = $guests{ $_[0] }{name} // '';
        return $name eq '' ? "VM $_[0]" : $named{ lc($name) } > 1 ? "$name ($_[0])" : $name;
    };
    my $here = sub { my $guest = $guests{ $_[0] }; $guest && ($guest->{node} // '') eq $node };

    my (@jobs, %covered, %gone);
    for my $job (@{ pvesh('/cluster/backup') }) {
        my $id = $job->{id} // '';
        next if $id !~ /^[\w:.-]+$/;
        my $included = eval { pvesh("/cluster/backup/$id/included_volumes") };
        if (!$included) {
            $lists_all = 0;
            push @problems, "Couldn't read which virtual machines the backup job $id covers: " . words($@);
            next;
        }
        my $enabled = !defined($job->{enabled}) || $job->{enabled} ? 1 : 0;
        my %ids;
        for my $guest (@{ $included->{children} || [] }) {
            my $vmid = int($guest->{id});
            if (!$guests{$vmid}) { $gone{$vmid} = 1 if $enabled; next }
            $ids{$vmid} = 1;
            $covered{$vmid} ||= $enabled;
        }
        push @jobs, { %$job, enabled => $enabled, guests => \%ids, storage => $job->{storage} // '' };
    }

    my @mine = sort { $a <=> $b } grep { $here->($_) } keys %guests;
    my @bare = grep { !exists($covered{$_}) && !$guests{$_}{template} } @mine;
    if ($lists_all && @bare) {
        push @problems, @jobs
            ? "Not in any backup job: " . list_some(map { my $name = $title->($_); $name =~ /\b$_\)?$/ ? $name : "$name ($_)" } @bare) . "."
            : "No backup jobs are set up.";
    }
    push @problems, "A backup job still lists guests that no longer exist: " . list_some(sort { $a <=> $b } keys %gone) . "." if %gone;

    my @tasks = sort { $b->{starttime} <=> $a->{starttime} }
        @{ pvesh("/nodes/$node/tasks", '--typefilter', 'vzdump', '--source', 'all', '--since', $now - $LOOK_BACK, '--limit', 500) };
    my (%seen, %run, %running, %snapshots, $unexplained, $storages);
    # Names a snapshot the way its Proxmox Backup Server does, so MyPortal can tell that both mean the same backup.
    my $locate = sub {
        my ($storage, $snapshot) = @_;
        my $configured = $storages ? undef : eval { pvesh('/storage') };
        $storages //= { map { ($_->{storage} => $_) } @{ $configured || [] } };
        my $datastore = ($storages->{$storage} || {})->{datastore} // return undef;
        return join('|', $datastore, $storages->{$storage}{namespace} // '', $snapshot);
    };
    my $keep = sub {
        my ($vmid, $result, $ended) = @_;
        return if $run{$vmid} || !exists($covered{$vmid});
        $run{$vmid} = { %$result, ended => $result->{ended} // $ended };
    };
    for my $task (@tasks) {
        next if $seen{ $task->{upid} }++;
        last if $task->{starttime} < $now - $RECENT && !grep { exists($covered{$_}) && !$run{$_} } @mine;
        my $log = read_log($task->{upid});
        my $command = $log->{command};
        my ($storage) = ($command // '') =~ /--storage\s+(\S+)/;
        $storage = ($storage // '') =~ s/'//gr;
        # Without its first line, a task can't be told from a scheduled one.
        my $scheduled = !defined($command) || $command =~ /--quiet\s+'?1/;
        # A backup started by hand counts when it goes where the guest's own jobs put theirs.
        my $counts = sub { my ($vmid) = @_; $scheduled || grep { $_->{guests}{$vmid} && $_->{storage} eq $storage } @jobs };

        my $status = $task->{status} // '';
        my $ended = $task->{endtime};
        if (!$ended) {
            $running{ $log->{current} } = 1 if defined($log->{current});
        } elsif (defined($log->{current})) {
            $log->{results}{ $log->{current} } //= { result => 'failed', detail => "The backup stopped before it finished: " . words($status || 'no reason given') };
        }
        for my $vmid (keys %{ $log->{results} }) {
            my $result = $log->{results}{$vmid};
            # The newest one in each place, as a guest's latest backup may have gone elsewhere.
            if (my $snapshot = $result->{snapshot} && $locate->($storage, $result->{snapshot})) {
                $snapshots{$vmid}{ $snapshot =~ s/[^|]*$//r } //= $snapshot;
            }
            $keep->($vmid, $result, $ended // $now) if $counts->($vmid);
        }
        next if !$ended || $status =~ /^(OK|WARNINGS: \d+|job errors)$/;

        # The task stopped early, so the guests it didn't reach have no backup.
        my $reason = $log->{error} // words($status || 'no reason given');
        my @meant;
        if (defined($command) && $command =~ /^(\d+(?:\s+\d+)*)(?:\s|$)/) {
            @meant = split(/\s+/, $1);
        } elsif (!defined($command) && ($task->{id} // '') =~ /^\d+$/) {
            @meant = ($task->{id});
        } else {
            my @could_be = grep { $_->{enabled} } @jobs;
            if (defined($command)) {
                my ($pool) = $command =~ /--pool\s+'?([^\s']+)/;
                @could_be = grep { $_->{storage} eq $storage && ($_->{pool} // '') eq ($pool // '') } @could_be;
            } elsif (my @quoted = grep { my $name = $_->{storage}; $name ne '' && $status =~ /'\Q$name\E'/ } @could_be) {
                @could_be = @quoted;
            }
            if (@could_be == 1) {
                @meant = keys %{ $could_be[0]{guests} };
            } elsif ($scheduled && $ended > $now - 86400) {
                $unexplained //= "A backup task stopped early at " . strftime('%d %b %H:%M', localtime($ended)) . ": $reason";
            }
        }
        for my $vmid (map { int } @meant) {
            $keep->($vmid, { result => 'failed', detail => "The backup job stopped before this backup: $reason" }, $ended)
                if $here->($vmid) && $counts->($vmid);
        }
    }
    push @problems, $unexplained if $unexplained;

    for my $vmid (sort { $a <=> $b } keys %covered) {
        my $local = $here->($vmid);
        my $run = $run{$vmid};
        next if !$local && (!$run || $run->{ended} < $now - $RECENT);
        push @entries, {
            product => 'proxmox', id => "$identity/$vmid", name => $title->($vmid),
            type => (($guests{$vmid}{type} // '') eq 'lxc' ? 'Container' : 'Virtual machine') . " $vmid",
            enabled => yes($covered{$vmid}), running => yes($running{$vmid}), moved => yes(!$local),
            run => $run ? { ended => utc($run->{ended}), result => $run->{result}, detail => $run->{detail} // '' } : undef,
            snapshots => [sort values %{ $snapshots{$vmid} || {} }],
        };
    }
}

# How a Proxmox Backup Server task ended.
sub outcome {
    my ($status, $ended) = @_;
    my ($result, $detail) = $status eq 'OK' ? ('success', 'Finished successfully.')
        : $status =~ /^WARNINGS: (\d+)/ ? ('warning', "Finished with $1 warning" . ($1 == 1 ? '.' : 's.'))
        : ('failed', $status eq 'unknown' || $status eq '' ? 'It stopped without a result.' : words($status));
    return { ended => utc($ended), result => $result, detail => $detail };
}

sub check_server_jobs {
    my (@found, @unscheduled, @trouble);
    my $complete = 1;
    my $read = sub {
        my ($what, $code) = @_;
        my $answer = eval { $code->() };
        return @$answer if $answer;
        $complete = 0;
        push @trouble, "Couldn't read the $what: " . words($@);
        return;
    };
    my $add = sub {
        my ($id, $name, $type, $job) = @_;
        my $ended = $job->{'last-run-endtime'};
        push @unscheduled, $name if !$job->{schedule};
        push @found, {
            product => 'pbs', id => $id, name => $name, type => $type, schedule => $job->{schedule}, enabled => yes($job->{schedule}),
            running => yes(!$ended && $job->{'last-run-upid'}), run => $ended ? outcome($job->{'last-run-state'} // '', $ended) : undef,
        };
    };
    my $place = sub { my ($store, $ns) = @_; return ($store // '?') . (($ns // '') ne '' ? "/$ns" : '') };

    # Before version 3.3 there were only pull jobs, and no option to ask for both.
    for my $job ($read->('sync jobs', sub { eval { pbs('/admin/sync', '--sync-direction', 'all') } || pbs('/admin/sync') })) {
        my $far = ($job->{remote} // 'this server') . ':' . $place->($job->{'remote-store'}, $job->{'remote-ns'});
        my $near = $place->($job->{store}, $job->{ns});
        my $push = ($job->{'sync-direction'} // 'pull') eq 'push';
        my $name = $job->{id} !~ /^s-[0-9a-f]{8}-[0-9a-f]{4}$/ ? $job->{id} : $push ? "$near to $far" : "$far to $near";
        $add->("sync/$job->{id}", "Sync $name", $push ? "Sends $near to $far" : "Copies $far to $near", $job);
    }
    for my $job ($read->('verify jobs', sub { pbs('/admin/verify') })) {
        my $near = $place->($job->{store}, $job->{ns});
        $add->("verify/$job->{id}", 'Verify ' . ($job->{id} =~ /^v-[0-9a-f]{8}-[0-9a-f]{4}$/ ? $near : $job->{id}), "Datastore $near", $job);
    }
    my %collected;
    for my $job ($read->('garbage collection', sub { pbs('/admin/gc') })) {
        $collected{ $job->{store} } = 1;
        $add->("gc/$job->{store}", "Garbage collection $job->{store}", "Datastore $job->{store}", $job);
    }
    if (%collected) {
        # An offline datastore is left out of the list, which doesn't mean its job is gone.
        if (my @offline = grep { !$collected{$_} } map { $_->{store} } $read->('datastores', sub { pbs('/admin/datastore') })) {
            $complete = 0;
            push @trouble, "Datastore " . list_some(@offline) . " can't be read right now.";
        }
    }
    push @trouble, "No schedule is set for " . list_some(@unscheduled) . "." if @unscheduled;
    push @entries, @found;
    push @products, { key => 'pbs', lists_all => yes($complete), problem => @trouble ? join(' ', @trouble) : undef };
}

# Backups that clients sent here. Copies made by a sync job have no task of their own.
sub check_received {
    my (%groups, %named);
    my $tasks = pbs('/nodes/localhost/tasks', '--typefilter', 'backup', '--since', $now - 8 * 86400, '--limit', 5000);
    for my $task (sort { $b->{starttime} <=> $a->{starttime} } @$tasks) {
        next if ($task->{worker_type} // '') ne 'backup' || $task->{upid} !~ /^UPID:[^\/\s]+$/;
        open(my $in, '<', sprintf('/var/log/proxmox-backup/tasks/%02X/%s', $task->{pstart} % 256, $task->{upid})) or next;
        my ($store, $path, $type, $id, $time);
        while (my $line = <$in>) {
            ($store, $path, $type, $id, $time) = ($1, $2 // '', $3, $4, $5)
                if $line =~ /starting new backup on datastore '([^']+)'.*?: "(ns\/.+\/)?(vm|ct|host)\/([^"\/]+)\/([\dTZ:-]+)"/;
            last if $store || $. >= 5;
        }
        next if !$store;
        my $ns = join('/', $path =~ /\Gns\/([^\/]+)\//g);
        my $group = $groups{"$store/$ns/$type/$id"} //= { store => $store, ns => $ns, type => $type, id => $id, times => [] };
        if (!$task->{endtime}) { $group->{running} = 1; next }
        my $run = outcome($task->{status} // '', $task->{endtime});
        $group->{run} //= $run;
        $group->{since} = utc($task->{endtime});
        push @{ $group->{times} }, $time if $run->{result} ne 'failed' && @{ $group->{times} } < 10;
    }
    my %kind = (vm => ['VM ', 'Virtual machine'], ct => ['Container ', 'Container'], host => ['', 'Host']);
    $named{"$_->{type}/$_->{id}"}++ for values %groups;
    for my $key (sort keys %groups) {
        my $group = $groups{$key};
        next if !$group->{run};
        my $place = $group->{store} . ($group->{ns} ne '' ? "/$group->{ns}" : '');
        my $name = $kind{ $group->{type} }[0] . $group->{id};
        push @entries, {
            product => 'pbs_backup', id => $key, name => $named{"$group->{type}/$group->{id}"} > 1 ? "$name ($place)" : $name,
            type => "$kind{ $group->{type} }[1] in $place", running => yes($group->{running}), run => $group->{run}, since => $group->{since},
            place => $place, snapshots => [map { "$group->{store}|$group->{ns}|$group->{type}/$group->{id}/$_" } @{ $group->{times} }],
        };
    }
    push @products, { key => 'pbs_backup', lists_all => JSON::PP::false, problem => undef };
}

my $found;
if (-d '/etc/pve') {
    $found = 1;
    eval { check(); 1 } or do { $lists_all = 0; push @problems, "The backups couldn't be read: " . words($@) };
    push @products, { key => 'proxmox', lists_all => yes($lists_all), problem => @problems ? join(' ', @problems) : undef };
}
if (-x '/usr/sbin/proxmox-backup-debug') {
    $found = 1;
    check_server_jobs();
    eval { check_received(); 1 }
        or push @products, { key => 'pbs_backup', lists_all => JSON::PP::false, problem => "The received backups couldn't be read: " . words($@) };
}
print "This device isn't a Proxmox host.\n" if !$found;
binmode(STDOUT, ':encoding(UTF-8)');
print "$_->{name}: " . ($_->{run} ? "$_->{run}{result}, $_->{run}{ended}" : 'no finished run') . "\n" for @entries;
print "$_->{problem}\n" for grep { defined($_->{problem}) } @products;
my $report = encode_json({ version => 1, products => \@products, jobs => \@entries });
gzip(\$report => \my $packed) or die "The report could not be packed.\n";
print "##myportal-backups=" . encode_base64($packed, '') . "\n";
PERL

#!/usr/bin/env bash
# MyPortal backup check for Proxmox VE. Reads which virtual machines and containers this node's scheduled
# backup jobs cover and how each one's last backup ended, and prints them on one line for MyPortal.
# It changes nothing. Perl comes with Proxmox VE.
export LC_ALL=C
echo "Checking the backups on this Proxmox VE host."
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
my (@problems, @entries);
my $lists_all = 1;

sub pvesh {
    my ($path, @args) = @_;
    my ($log, $log_path) = tempfile(UNLINK => 1);
    my $pid = open(my $out, '-|') // die "pvesh could not be started: $!\n";
    if (!$pid) {
        open(STDERR, '>&', $log);
        alarm(120);
        exec('pvesh', 'get', $path, '--output-format', 'json', @args) or exit(127);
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
    my ($current, $last, @warnings);
    while (my $line = <$in>) {
        $line = decode('UTF-8', $line);
        $line =~ s/[\r\n]+$//;
        if ($line =~ /^INFO: starting new backup job: vzdump\s*(.*)/) {
            $log->{command} = $1;
        } elsif ($line =~ /^INFO: Starting Backup of VM (\d+) /) {
            ($current, $last, @warnings) = (int($1), undef);
        } elsif ($line =~ /^INFO: Finished Backup of VM (\d+)\b/) {
            $last = $log->{results}{ int($1) } = @warnings
                ? { result => 'warning', detail => "Finished with a warning: " . words($warnings[0]) } : { result => 'success' };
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
    my (%seen, %run, %running, $unexplained);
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
            $keep->($vmid, $log->{results}{$vmid}, $ended // $now) if $counts->($vmid);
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
            enabled => $covered{$vmid} ? JSON::PP::true : JSON::PP::false,
            running => $running{$vmid} ? JSON::PP::true : JSON::PP::false,
            moved => $local ? JSON::PP::false : JSON::PP::true,
            run => $run ? { ended => strftime('%Y-%m-%dT%H:%M:%SZ', gmtime($run->{ended})), result => $run->{result}, detail => $run->{detail} // '' } : undef,
        };
    }
}

my @products;
if (-d '/etc/pve') {
    eval { check(); 1 } or do { $lists_all = 0; push @problems, "The backups couldn't be read: " . words($@) };
    @products = ({ key => 'proxmox', lists_all => $lists_all ? JSON::PP::true : JSON::PP::false, problem => @problems ? join(' ', @problems) : undef });
    print "$_->{name}: " . ($_->{run} ? "$_->{run}{result}, $_->{run}{ended}" : 'no finished backup') . "\n" for map { { %$_, name => Encode::encode('UTF-8', $_->{name}) } } @entries;
    print Encode::encode('UTF-8', "$_\n") for @problems;
} else {
    print "This device isn't a Proxmox VE host.\n";
}
my $report = encode_json({ version => 1, products => \@products, jobs => \@entries });
gzip(\$report => \my $packed) or die "The report could not be packed.\n";
print "##myportal-backups=" . encode_base64($packed, '') . "\n";
PERL

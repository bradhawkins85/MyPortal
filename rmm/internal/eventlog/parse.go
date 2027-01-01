package eventlog

import (
	"regexp"
	"strings"
	"time"
)

// A line of a log file, split into what MyPortal stores.
type parsedLine struct {
	created time.Time
	host    string
	program string
	message string
	level   int // 1 critical, 2 error, 3 warning, 4 information, 5 verbose
}

const (
	levelCritical = 1 + iota
	levelError
	levelWarning
	levelInformation
	levelVerbose
)

var (
	// "Jan  2 15:04:05 ", with a weekday and fractions in macOS's wifi.log.
	classicTime = regexp.MustCompile(`^(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) )?([A-Z][a-z]{2} [ \d]\d \d{2}:\d{2}:\d{2})(?:\.\d+)? (.*)$`)
	// "2026-01-02T15:04:05.123456+10:00 ", "2026-01-02 15:04:05,123 " and "2026/01/02 15:04:05 ".
	isoTime = regexp.MustCompile(`^(\d{4})[-/](\d{2})[-/](\d{2})[T ](\d{2}:\d{2}:\d{2})(?:[.,]\d+)?(Z|[+-]\d{2}(?::?\d{2})?)?(?: (.*))?$`)
	// "host program[123]: message" as syslog writes it, and macOS's
	// "host program[123] (label) <Notice>: message".
	syslogLine = regexp.MustCompile(`^(\S+) (?:([^\[\]:]{1,100})\[\d+\]|([^\s\[\]:]+))(?: \([^)]*\))?(?: <(\w+)>)?: ?(.*)$`)

	ansiEscape = regexp.MustCompile("\x1b\\[[0-9;]*[A-Za-z]")

	levelNames = map[string]int{
		"emerg": levelCritical, "emergency": levelCritical, "alert": levelCritical, "crit": levelCritical,
		"critical": levelCritical, "fatal": levelCritical, "panic": levelCritical,
		"error": levelError, "err": levelError, "severe": levelError,
		"warning": levelWarning, "warn": levelWarning,
		"notice": levelInformation, "info": levelInformation, "information": levelInformation,
		"debug": levelVerbose, "trace": levelVerbose, "verbose": levelVerbose,
	}
	// A level the program wrote as one: "WARNING", "[error]", "[core:error]", "level=info".
	upperLevel  = regexp.MustCompile(`\b(EMERG|EMERGENCY|ALERT|CRIT|CRITICAL|FATAL|PANIC|ERROR|ERR|SEVERE|WARNING|WARN|NOTICE|INFO|DEBUG|TRACE)\b`)
	markedLevel = regexp.MustCompile(`(?i)(?:\blevel="?|\[(?:\w+:)?)(emerg|alert|crit|critical|fatal|panic|error|err|severe|warning|warn|notice|info|debug|trace)\b`)
	// Otherwise the wording decides, leaving out "no errors" and the like.
	noProblem     = regexp.MustCompile(`(?i)\b(?:no|0|zero|without)(?: any)? (?:errors?|warnings?|failures?)\b`)
	criticalWords = regexp.MustCompile(`(?i)\b(?:emergency|critical|fatal|panic)\b`)
	errorWords    = regexp.MustCompile(`(?i)\b(?:errors?|failed|failure)\b`)
	warningWords  = regexp.MustCompile(`(?i)\bwarn(?:ing)?s?\b`)
)

// levelOf works out how severe a message is from its text: log files rarely
// say, and lines that give no hint count as information.
func levelOf(message string) int {
	start := message
	if len(start) > 120 {
		start = start[:120]
	}
	for _, pattern := range []*regexp.Regexp{markedLevel, upperLevel} {
		if match := pattern.FindStringSubmatch(start); match != nil {
			return levelNames[strings.ToLower(match[1])]
		}
	}
	message = noProblem.ReplaceAllString(message, "")
	switch {
	case criticalWords.MatchString(message):
		return levelCritical
	case errorWords.MatchString(message):
		return levelError
	case warningWords.MatchString(message):
		return levelWarning
	}
	return levelInformation
}

// parseLine reads the time, host, program and level from a line, whichever of
// them it has. A line without a time gets now.
func parseLine(text string, now time.Time) parsedLine {
	line := parsedLine{created: now, message: text}
	syslog := false
	if match := classicTime.FindStringSubmatch(text); match != nil {
		if created, err := time.ParseInLocation("Jan _2 15:04:05", match[1], now.Location()); err == nil {
			line.created = withYear(created, now)
			line.message = match[2]
			syslog = true
		}
	} else if match := isoTime.FindStringSubmatch(text); match != nil {
		if created, ok := parseISO(match, now.Location()); ok {
			line.created = created
			line.message = match[6]
			// Syslog times have a zone; other programs' dates are not
			// followed by a host.
			syslog = match[5] != ""
		}
	}
	if line.created.After(now.Add(24 * time.Hour)) {
		line.created = now
	}
	if syslog {
		if match := syslogLine.FindStringSubmatch(line.message); match != nil {
			if program := strings.TrimSpace(match[2] + match[3]); program != "" {
				line.host, line.program, line.message = match[1], program, match[5]
				line.level = levelNames[strings.ToLower(match[4])]
			}
		}
	}
	line.message = strings.TrimSpace(line.message)
	if line.level == 0 {
		line.level = levelOf(line.message)
	}
	return line
}

// withYear adds the year a syslog time leaves out: this one, or last year's
// for a December line read in January.
func withYear(t, now time.Time) time.Time {
	at := func(year int) time.Time {
		return time.Date(year, t.Month(), t.Day(), t.Hour(), t.Minute(), t.Second(), 0, now.Location())
	}
	created := at(now.Year())
	if created.After(now.Add(24 * time.Hour)) {
		return at(now.Year() - 1)
	}
	return created
}

func parseISO(match []string, local *time.Location) (time.Time, bool) {
	value, layout := match[1]+"-"+match[2]+"-"+match[3]+" "+match[4], "2006-01-02 15:04:05"
	zone := strings.Replace(match[5], ":", "", 1)
	switch len(zone) {
	case 0:
	case 1: // Z
		local = time.UTC
	case 3:
		value, layout = value+zone, layout+"-07"
	default:
		value, layout = value+zone, layout+"-0700"
	}
	created, err := time.ParseInLocation(layout, value, local)
	return created, err == nil
}

// cleanLine drops colour codes and characters that do not belong in text. A
// line of binary data becomes empty.
func cleanLine(data []byte) string {
	// A log truncated while its program writes on starts with empty bytes.
	text := strings.TrimLeft(string(data), "\x00")
	if strings.ContainsRune(text, 0) {
		return ""
	}
	text = ansiEscape.ReplaceAllString(strings.ToValidUTF8(text, "\uFFFD"), "")
	return strings.TrimRight(strings.Map(func(r rune) rune {
		if (r < 0x20 && r != '\t' && r != '\n') || r == 0x7f {
			return -1
		}
		return r
	}, text), " \t\n")
}

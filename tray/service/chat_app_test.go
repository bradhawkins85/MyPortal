package main

import (
	"errors"
	"testing"
	"time"

	"github.com/bradhawkins85/myportal-tray/internal/api"
)

func TestChatAppWanted(t *testing.T) {
	for name, tc := range map[string]struct {
		cfg       *api.ConfigResponse
		installed bool
		want      bool
	}{
		"no config yet":             {nil, true, false},
		"chat off":                  {&api.ConfigResponse{}, false, false},
		"chat on":                   {&api.ConfigResponse{ChatEnabled: true}, false, true},
		"chat off, still installed": {&api.ConfigResponse{}, true, true},
		"browser mode":              {&api.ConfigResponse{ChatEnabled: true, ChatClientMode: "browser"}, true, false},
		"chat app only":             {&api.ConfigResponse{ChatEnabled: true, ChatClientMode: "shell"}, false, true},
	} {
		if got := chatAppWanted(tc.cfg, tc.installed); got != tc.want {
			t.Errorf("%s: got %v want %v", name, got, tc.want)
		}
	}
}

func TestChatAppSchedule(t *testing.T) {
	now := time.Date(2026, 12, 22, 0, 0, 0, 0, time.UTC)
	s := chatAppSchedule{stagger: func(limit time.Duration) time.Duration { return limit }}

	if s.due(now, false) || s.due(now, true) {
		t.Fatal("the first download must be staggered")
	}
	now = now.Add(chatAppStagger)
	if !s.due(now, true) {
		t.Fatal("not due after the stagger")
	}
	failure := errors.New("offline")
	last := time.Duration(0)
	for i := 0; i < 8; i++ {
		s.done(now, failure)
		wait := s.next.Sub(now)
		if wait < last || wait > chatAppCheckInterval*6/5 {
			t.Fatalf("retry %d waits %v after %v", i, wait, last)
		}
		last = wait
	}
	s.done(now, nil)
	if s.retry != 0 || s.due(now.Add(chatAppCheckInterval-time.Minute), true) {
		t.Fatal("a success must reset the retry delay and wait for the next check")
	}
	// Turning chat off and on again staggers the next download too.
	s.due(now, false)
	if s.due(now, true) {
		t.Fatal("not staggered after chat was turned back on")
	}
}

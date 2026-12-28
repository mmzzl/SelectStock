package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestDailyScheduleOncePerDayAcrossRestart(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	mem := loadMemory()
	s := sampleSnapshot()
	rules := builtinRuleDigest()
	wed := time.Date(2026, 12, 30, 8, 55, 0, 0, time.Local) // Wednesday

	evs := (dailyScheduler{}).due(wed, &s, rules, mem)
	if len(evs) != 1 || evs[0].Title != "盘前简报" || !strings.HasPrefix(evs[0].Key, "daily:") {
		t.Fatalf("expected premarket briefing, got %+v", evs)
	}
	if !strings.Contains(evs[0].Body, "002414") || !strings.Contains(evs[0].Body, "000620") {
		t.Fatalf("briefing not grounded in snapshot: %q", evs[0].Body)
	}
	// Same window again must not duplicate.
	if got := (dailyScheduler{}).due(wed.Add(5*time.Minute), &s, rules, mem); len(got) != 0 {
		t.Fatalf("duplicate briefing: %+v", got)
	}
	// Restart reloads memory from disk: still no duplicate.
	mem2 := loadMemory()
	if got := (dailyScheduler{}).due(wed.Add(10*time.Minute), &s, rules, mem2); len(got) != 0 {
		t.Fatalf("briefing repeated after restart: %+v", got)
	}
	// Later task on the same day fires once.
	close := time.Date(2026, 12, 30, 15, 15, 0, 0, time.Local)
	evs2 := (dailyScheduler{}).due(close, &s, rules, mem2)
	if len(evs2) != 1 || evs2[0].Title != "收盘日报" {
		t.Fatalf("expected close report, got %+v", evs2)
	}
	if !strings.Contains(evs2[0].Body, "%") || strings.Contains(evs2[0].Body, "%%") {
		t.Fatalf("bad percent formatting in close report: %q", evs2[0].Body)
	}
}

func TestDailyScheduleWeekendAndOutOfWindow(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	mem := loadMemory()
	s := sampleSnapshot()
	rules := builtinRuleDigest()
	sat := time.Date(2026, 12, 26, 8, 55, 0, 0, time.Local)
	if got := (dailyScheduler{}).due(sat, &s, rules, mem); len(got) != 0 {
		t.Fatalf("weekend should not fire: %+v", got)
	}
	tueLate := time.Date(2026, 12, 29, 12, 0, 0, 0, time.Local)
	if got := (dailyScheduler{}).due(tueLate, &s, rules, mem); len(got) != 0 {
		t.Fatalf("out-of-window task should not replay: %+v", got)
	}
	s.APIOnline = false
	tue := time.Date(2026, 12, 29, 8, 55, 0, 0, time.Local)
	if got := (dailyScheduler{}).due(tue, &s, rules, mem); len(got) != 0 {
		t.Fatalf("offline should not fire: %+v", got)
	}
}

func TestMemoryLongTermRetentionAndArchive(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	m := loadMemory()
	for i := 0; i < 120; i++ {
		m.remember("问题"+itoa(i), "回答"+itoa(i))
	}
	if len(m.History) != maxMemoryHistory {
		t.Fatalf("history cap = %d, got %d", maxMemoryHistory, len(m.History))
	}
	arch := filepath.Join(filepath.Dir(memoryPath()), "archive", time.Now().Format("2006-01")+".jsonl")
	b, err := os.ReadFile(arch)
	if err != nil {
		t.Fatalf("archive not written: %v", err)
	}
	if lines := strings.Count(string(b), "\n"); lines < 40 {
		t.Fatalf("expected >=40 archived turns, got %d", lines)
	}
	m.remember("记住我喜欢简洁回复", "好的，记下啦～")
	// Simulate restart and verify hot memory + visible turns survive.
	m2 := loadMemory()
	if len(m2.Facts) != 1 || !strings.Contains(m2.Facts[0], "简洁") {
		t.Fatalf("long-term fact lost after restart: %+v", m2.Facts)
	}
	recent := m2.recentTurns(4)
	if len(recent) != 4 || recent[3].Text != "好的，记下啦～" {
		t.Fatalf("recent turns not restored: %+v", recent)
	}
}

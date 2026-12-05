package cytindexer

import (
	"strings"
	"sync"
	"testing"
)

// TestConcurrentErrorsKeepTheirMessage checks that a failing call reads its own
// thread-local error. Successful calls clear the error on whichever OS thread
// runs them, so a goroutine moved to another thread between the failing call and
// the cyt_get_last_error read would get the generic message instead.
func TestConcurrentErrorsKeepTheirMessage(t *testing.T) {
	const goroutines = 16
	const rounds = 200
	var wg sync.WaitGroup
	failures := make(chan string, goroutines)
	for range goroutines {
		wg.Go(func() {
			for range rounds {
				if _, err := CatalogToolCount(`{"json":[],"md":[]}`); err != nil {
					failures <- "unexpected error: " + err.Error()
					return
				}
				_, err := CatalogToolCount("{not json")
				if err == nil {
					failures <- "invalid JSON accepted"
					return
				}
				if !strings.Contains(err.Error(), "data_json") {
					failures <- "lost error message: " + err.Error()
					return
				}
			}
		})
	}
	wg.Wait()
	close(failures)
	for msg := range failures {
		t.Fatal(msg)
	}
}

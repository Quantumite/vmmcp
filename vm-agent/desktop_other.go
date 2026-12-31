//go:build !windows

package main

import (
	"context"
	"errors"
	"sync"
)

// Only Windows has a desktop helper: elsewhere a service can already reach the
// user's display, or there is none.

func startDesktop(context.Context, *Agent, *sync.WaitGroup) Desktop { return nil }

func runDesktopHelper() error { return errors.New("the desktop helper exists only on Windows") }

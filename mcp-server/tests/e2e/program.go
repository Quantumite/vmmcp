// The compiled program that the end-to-end tests put on a guest and run.
package main

import (
	"fmt"
	"os"
	"runtime"
)

func main() {
	fmt.Printf("%s/%s %v %d\n", runtime.GOOS, runtime.GOARCH, os.Args[1:], len(os.Args)-1)
	fmt.Fprintln(os.Stderr, "to stderr")
	os.Exit(7)
}

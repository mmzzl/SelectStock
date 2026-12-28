package main

import (
	"log"

	"github.com/egoist/mygo"
)

func main() {
	mygo.App.WhenReady(func() {
		mygo.App.SetName("SelectStock 小助理")
		a := newAssistantApp()
		a.start()
	})
	err := mygo.App.Run()
	if activeAssistant != nil {
		activeAssistant.Close()
	}
	if err != nil {
		log.Fatal(err)
	}
}

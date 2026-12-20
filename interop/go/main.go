// Reads skill outcomes with the official Go SDK.
//
//	go mod init interop && go get github.com/a2aproject/a2a-go/v2@v2.9.0
//	go run . http://127.0.0.1:9700
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"log"
	"os"

	"github.com/a2aproject/a2a-go/v2/a2a"
	"github.com/a2aproject/a2a-go/v2/a2aclient"
	"github.com/a2aproject/a2a-go/v2/a2aclient/agentcard"
)

const uri = "https://example.com/a2a/extensions/skill-outcome/v1"
const want = `{"skillOutcomes":[{"artifactIds":["flights"],"skillId":"flight-search","status":"SKILL_OUTCOME_STATUS_COMPLETED","usageQuantities":[{"quantity":1,"unit":"search"}]},{"skillId":"book-hotel","status":"SKILL_OUTCOME_STATUS_FAILED"}]}`

func last(ctx context.Context, client *a2aclient.Client) *a2a.TaskStatusUpdateEvent {
	msg := a2a.NewMessage(a2a.MessageRoleUser, a2a.NewTextPart("hotel full"))
	var update *a2a.TaskStatusUpdateEvent
	for event, err := range client.SendStreamingMessage(ctx, &a2a.SendMessageRequest{Message: msg}) {
		if err != nil {
			log.Fatal(err)
		}
		if u, ok := event.(*a2a.TaskStatusUpdateEvent); ok {
			update = u
		}
	}
	return update
}

func main() {
	ctx := context.Background()
	card, err := agentcard.DefaultResolver.Resolve(ctx, os.Args[1])
	if err != nil {
		log.Fatal(err)
	}
	client, err := a2aclient.NewFromCard(ctx, card)
	if err != nil {
		log.Fatal(err)
	}
	optedIn := a2aclient.AttachServiceParams(ctx, a2aclient.ServiceParams{"A2A-Extensions": {uri}})
	got, _ := json.Marshal(last(optedIn, client).Metadata[uri])
	if string(got) != want {
		log.Fatalf("got %s", got)
	}
	if record, ok := last(ctx, client).Metadata[uri]; ok {
		log.Fatalf("unexpected record %v", record)
	}
	fmt.Println("PASS Go SDK reads the record, and gets none without opting in")
}

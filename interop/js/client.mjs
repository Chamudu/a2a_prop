// Reads skill outcomes with the official JavaScript SDK.
//   npm install @a2a-js/sdk@1.3.0
//   node client.mjs http://127.0.0.1:9700
import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { ClientFactory, ServiceParameters, withA2AExtensions } from '@a2a-js/sdk/client';

const uri = 'https://example.com/a2a/extensions/skill-outcome/v1';
const client = await new ClientFactory().createFromUrl(process.argv[2]);
const params = () => ({
  tenant: '',
  message: {
    messageId: randomUUID(), contextId: '', taskId: '', role: 1,
    parts: [{ content: { $case: 'text', value: 'hotel full' }, filename: '', mediaType: 'text/plain' }],
    extensions: [], referenceTaskIds: [],
  },
});

async function last(options) {
  let update;
  for await (const event of client.sendMessageStream(params(), options)) {
    if (event.payload?.$case === 'statusUpdate') update = event.payload.value;
  }
  return update;
}

const reported = await last({ serviceParameters: ServiceParameters.create(withA2AExtensions(uri)) });
assert.deepEqual(reported.metadata[uri].skillOutcomes, [
  {
    skillId: 'flight-search',
    status: 'SKILL_OUTCOME_STATUS_COMPLETED',
    artifactIds: ['flights'],
    usageQuantities: [{ unit: 'search', quantity: 1 }],
  },
  { skillId: 'book-hotel', status: 'SKILL_OUTCOME_STATUS_FAILED' },
]);
const quiet = await last();
assert.equal(quiet.metadata?.[uri], undefined);
console.log('PASS JavaScript SDK reads the record, and gets none without opting in');

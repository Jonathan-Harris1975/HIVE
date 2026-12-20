import { WorkerEntrypoint } from "cloudflare:workers";
import worker, { readForReviewProducer } from "./worker.mjs";

export class VaultVerifiedProvenanceRead extends WorkerEntrypoint {
  fetch(request) {
    return readForReviewProducer(request, this.env);
  }
}

export default worker;

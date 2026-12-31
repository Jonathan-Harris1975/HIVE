import { DurableObject, WorkerEntrypoint } from 'cloudflare:workers';
import { approvedJob, sealApprovedSource } from './private-producer.mjs';
const deny=()=>Response.json({status:'denied'},{status:403,headers:{'cache-control':'no-store'}});

// Only separately reviewed operator input holds this named binding. The
// default fetch entrypoint is permanently denied, including workers.dev.
export class VaultPrivateSealProducer extends WorkerEntrypoint {
  async fetch(request) {
    const job=approvedJob(request,this.env);if(!job||!this.env.VAULT_PRODUCER_JOB_STATE)return deny();
    return this.env.VAULT_PRODUCER_JOB_STATE.getByName(this.env.VAULT_PRODUCER_INSTANCE+':'+job).fetch(request);
  }
}
export class VaultProducerJobState extends DurableObject {
  async fetch(request) {
    const job=approvedJob(request,this.env);if(!job)return deny();
    // Refuse misrouted requests to another object's reservation.
    const exact=this.env.VAULT_PRODUCER_JOB_STATE.idFromName(this.env.VAULT_PRODUCER_INSTANCE+':'+job);
    if(String(exact)!==String(this.ctx.id))return deny();
    return sealApprovedSource(request,this.env,{
      authorize:async(jobId,sourceDigest)=>{
        const authorized=await this.ctx.storage.transaction(async tx=>{
          const existing=await tx.get('authorization');
          if(existing){
            // Single-use authorization already established: consume a pending,
            // unexpired, identity-matched replay; deny anything else. The
            // custody reservation still enforces one provider call.
            if(existing.state!=='pending'||existing.expiresAt<=Math.floor(Date.now()/1000))return false;
            if(existing.job!==jobId||existing.source!==sourceDigest||existing.instance!==this.env.VAULT_PRODUCER_INSTANCE)return false;
            await tx.put('authorization',{...existing,state:'consumed'});
            return true;
          }
          // First authorization: bind job, source digest, instance identity and
          // a short expiry as a single-use pending slot.
          const issuedAt=Math.floor(Date.now()/1000);
          if(!Number.isSafeInteger(issuedAt)||issuedAt<=0)return false;
          await tx.put('authorization',{job:jobId,source:sourceDigest,instance:this.env.VAULT_PRODUCER_INSTANCE,
            issuedAt,expiresAt:issuedAt+90,state:'pending'});
          return true;
        });
        return authorized;
      },
      reserve:id=>this.ctx.storage.transaction(async tx=>{if(await tx.get('reservation'))return false;await tx.put('reservation',{job:id,state:'held'});return true;}),
      confirm:id=>this.ctx.storage.transaction(async tx=>{const record=await tx.get('reservation');if(record?.job!==id||record.state!=='held')return false;await tx.put('reservation',{job:id,state:'verified'});return true;}),
    });
  }
}
export default {fetch:deny};

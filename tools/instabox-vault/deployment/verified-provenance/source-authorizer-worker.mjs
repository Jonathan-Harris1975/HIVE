import { DurableObject, WorkerEntrypoint } from 'cloudflare:workers';
import { boundedInput, issueApprovedSource } from './source-authorizer.mjs';
const deny=()=>Response.json({status:'denied'},{status:403,headers:{'cache-control':'no-store'}});
// Only separately reviewed private operator input holds this named binding.
// An input caller cannot configure or sign an approved source.
export class VaultApprovedSourceAuthorization extends WorkerEntrypoint {
  async fetch(request) {
    const input=await boundedInput(request,this.env);
    if(!input||!this.env.VAULT_SOURCE_AUTHORIZATION_STATE)return deny();
    return this.env.VAULT_SOURCE_AUTHORIZATION_STATE.getByName(this.env.VAULT_PRODUCER_INSTANCE+':source').fetch(new Request(request.url,{
      method:'POST',redirect:'manual',headers:{'content-type':'application/json'},body:JSON.stringify(input),signal:request.signal
    }));
  }
}
export class VaultSourceAuthorizationState extends DurableObject {
  async fetch(request){
    const input=await boundedInput(request,this.env);
    if(!input||!this.env.VAULT_SOURCE_AUTHORIZATION_STATE||String(this.ctx.id)!==String(this.env.VAULT_SOURCE_AUTHORIZATION_STATE.idFromName(this.env.VAULT_PRODUCER_INSTANCE+':source')))return deny();
    return issueApprovedSource(input,this.env,{consume:(id,job)=>this.ctx.storage.transaction(async tx=>{
      // Independent ID and job tombstones prevent any second approval for
      // the same source job or approval ID, even after changed config.
      if(await tx.get('authorization:'+id)||await tx.get('job:'+job))return false;
      await tx.put('authorization:'+id,{job,state:'consumed'});
      await tx.put('job:'+job,{authorization:id,state:'consumed'});
      return true;
    })});
  }
}
export default {fetch:deny};

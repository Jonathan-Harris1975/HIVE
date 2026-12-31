// Verify independently signed, short-lived permission for exactly one source/job.
// The producer holds only the separate authorizer's public key. An input bearer
// holder cannot create a permission or change the approved bytes/recipient.
const ID=/^[a-f0-9]{32}$/;
const HEX=/^[a-f0-9]{64}$/;
const KID=/^[A-Za-z0-9_-]{8,80}$/;
const B64=/^[A-Za-z0-9_-]+$/;
const PRODUCER=/^[a-z][a-z0-9-]{1,39}$/;
const HEADER=['alg','kid','typ'];
const CLAIM=['aud','exp','iat','instance','iss','job_id','producer','purpose','size_bytes','source_sha256'];
const encoder=new TextEncoder();
const decoder=new TextDecoder('utf-8',{fatal:true,ignoreBOM:true});
const canonical=value=>JSON.stringify(value,Object.keys(value).sort());
const valid=(rule,value)=>typeof value==='string'&&rule.test(value)&&!/[\r\n]/.test(value);
const bytes=value=>Uint8Array.from(value.match(/../g),piece=>Number.parseInt(piece,16));
function decode(segment,max){
  if(!valid(B64,segment)||segment.length>max)throw Error('authorization denied');
  const raw=atob(segment.replaceAll('-','+').replaceAll('_','/')+'='.repeat((4-segment.length%4)%4));
  const data=Uint8Array.from(raw,c=>c.charCodeAt(0));
  if(btoa(raw).replaceAll('+','-').replaceAll('/','_').replace(/=+$/,'')!==segment)throw Error('authorization denied');
  return data;
}
function object(segment,max,keys){
  const raw=decoder.decode(decode(segment,max)),v=JSON.parse(raw);
  if(!v||Object.getPrototypeOf(v)!==Object.prototype||Object.keys(v).length!==keys.length||!keys.every(k=>Object.hasOwn(v,k))||canonical(v)!==raw)throw Error('authorization denied');
  return v;
}
export function sourceAuthorizationConfigured(env){
  return valid(KID,env?.VAULT_SOURCE_AUTHORIZATION_KID)&&valid(HEX,env?.VAULT_SOURCE_AUTHORIZATION_PUBLIC_KEY)
    &&valid(ID,env?.VAULT_PRODUCER_INSTANCE)&&valid(PRODUCER,env?.VAULT_PRODUCER_ID);
}
export async function verifySourceAuthorization(token,env,meta,now){
  try{
    if(!sourceAuthorizationConfigured(env)||typeof token!=='string'||token.length>2500||!Number.isSafeInteger(now)||now<=0)return false;
    const segments=token.split('.');if(segments.length!==3)return false;
    const [headerPart,claimPart,sigPart]=segments;
    const header=object(headerPart,512,HEADER),claim=object(claimPart,1800,CLAIM),signature=decode(sigPart,86);
    if(signature.length!==64||header.alg!=='EdDSA'||header.kid!==env.VAULT_SOURCE_AUTHORIZATION_KID||header.typ!=='hive-vault-source-authorization+jwt'
      ||claim.iss!=='hive-vault-owner-source-authorizer'||claim.aud!=='hive-vault-private-seal-producer'||claim.purpose!=='seal-approved-source'
      ||claim.instance!==env.VAULT_PRODUCER_INSTANCE||claim.producer!==env.VAULT_PRODUCER_ID
      ||!valid(ID,claim.job_id)||claim.job_id!==meta.jobId||!valid(HEX,claim.source_sha256)||claim.source_sha256!==meta.expected
      ||!Number.isSafeInteger(claim.size_bytes)||claim.size_bytes!==meta.length||claim.size_bytes<=0||claim.size_bytes>8*1024*1024
      ||!Number.isSafeInteger(claim.iat)||claim.iat<=0||!Number.isSafeInteger(claim.exp)||claim.iat>now||now>=claim.exp||claim.exp!==claim.iat+90)return false;
    const key=await crypto.subtle.importKey('raw',bytes(env.VAULT_SOURCE_AUTHORIZATION_PUBLIC_KEY),'Ed25519',false,['verify']);
    return await crypto.subtle.verify('Ed25519',key,signature,encoder.encode(headerPart+'.'+claimPart));
  }catch{return false;}
}

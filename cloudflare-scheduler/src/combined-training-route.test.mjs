import assert from "node:assert/strict";
import {test} from "node:test";
import {routeCombinedTraining} from "./combined-training-route.mjs";
const job={name:"nikke_pipeline_daily_1155",workflow:"nikke_pipeline_run.yml",ref:"main",inputs:{scope:"all"}};
const z={timeZone:"Asia/Taipei",date:"2026-12-13",dateTime:"2026-12-13T11:55:11"};
const slot="nikke_pipeline_daily_1155@2026-12-13T11:55";
const legacy=()=>"existing_combined_workflow";

test("default, other times and all other job types are unaffected",async()=>{
  assert.equal(await routeCombinedTraining(job,z,{},legacy),"existing_combined_workflow");
  assert.equal(await routeCombinedTraining({...job,inputs:{scope:"single"}},z,{NIKKE_PRIVATE_SLOT:slot},legacy),"existing_combined_workflow");
  assert.equal(await routeCombinedTraining(job,{...z,dateTime:"2026-12-13T11:56:00"},{NIKKE_PRIVATE_SLOT:slot},legacy),"existing_combined_workflow");
});

test("an accepted or already observed original never triggers a second writer",async()=>{
  let seen=0;
  const env={NIKKE_PRIVATE_SLOT:slot,NIKKE_PRIVATE:{async claim_combined_training(key){
    assert.equal(key,slot);
    return {slot,status: seen++===0 ? "private_accepted":"already_dispatched"};
  }}};
  const forbid=()=>assert.fail("would duplicate the combined job");
  assert.equal((await routeCombinedTraining(job,z,env,forbid)).status,"private_accepted");
  assert.equal((await routeCombinedTraining(job,z,env,forbid)).status,"already_dispatched");
});

test("only a definitive first legacy claim can dispatch while private routing is configured",async()=>{
  const make=fn=>({NIKKE_PRIVATE_SLOT:slot,NIKKE_PRIVATE:{claim_combined_training:fn}});
  assert.equal(await routeCombinedTraining(job,z,make(async()=>({slot,status:"legacy_first_dispatch"})),legacy),"existing_combined_workflow");
  const forbid=()=>assert.fail("uncertain outcome must not start a second job");
  for(const fn of [async()=>{throw Error("timeout")},async()=>({slot:"wrong",status:"legacy_first_dispatch"})])
    assert.equal((await routeCombinedTraining(job,z,make(fn),forbid)).status,"private_claim_unconfirmed");
});

test("the Python Worker RPC string uses the same no-duplicate protocol",async()=>{
  const config={NIKKE_PRIVATE_SLOT:slot,NIKKE_PRIVATE:{
    async claim_combined_training(){return JSON.stringify({slot,status:"private_accepted"});}
  }};
  assert.equal((await routeCombinedTraining(job,z,config,()=>assert.fail("do not redispatch"))).status,
               "private_accepted");
});

const JOBS = Object.freeze({
  nikke_pipeline_daily_1155: "11:55",
  nikke_pipeline_daily_1755: "17:55",
});

// Private claim transport. Unconfigured schedules keep their exact legacy
// route. A configured claim with a lost reply is not permission to dispatch
// another copy. No roster, credentials or user content crosses this call.
export async function routeCombinedTraining(job, zoned, env, dispatchLegacy) {
  const hhmm = JOBS[job.name];
  const sameJob = typeof hhmm === "string" &&
    job.workflow === "nikke_pipeline_run.yml" && job.ref === "main" &&
    job.inputs?.scope === "all" && !job.inputs?.account &&
    zoned.timeZone === "Asia/Taipei" &&
    /^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(zoned.date) &&
    zoned.dateTime.startsWith(zoned.date+"T"+hhmm+":");
  const slot = sameJob ? job.name+"@"+zoned.date+"T"+hhmm : null;
  if (!slot || env.NIKKE_PRIVATE_SLOT !== slot) return dispatchLegacy();
  const held = status => ({name:job.name,scope:"all",ok:false,status});
  if (typeof env.NIKKE_PRIVATE?.claim_combined_training !== "function") return held("private_claim_unavailable");
  let d;
  try {
    d = await env.NIKKE_PRIVATE.claim_combined_training(slot);
    if (typeof d === "string") d=JSON.parse(d);
  } catch {
    return held("private_claim_unconfirmed");
  }
  if (!d || d.slot!==slot) return held("private_claim_unconfirmed");
  if (d.status==="legacy_first_dispatch") return dispatchLegacy();
  if (["private_accepted","already_dispatched"].includes(d.status)) {
    return {name:job.name,scope:"all",ok:true,status:d.status};
  }
  return held("private_claim_unconfirmed");
}

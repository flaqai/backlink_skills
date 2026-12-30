// Run only on the configured named instance. No navigation or account operations.
const answer = value => console.log("CNB_BIND=" + JSON.stringify(value));
const norm = s => (s ?? "").trim().toLowerCase();
const matching = (rows, name) => rows.filter(p => norm(p.name) === norm(name));
async function provision() {
  const inventory = await profiles();
  if (q.op === "list") return {
    canCreate: typeof ego.createProfile === "function",
    profiles: inventory.map(({id,name}) => ({id,name})),
    spaces: (await listTaskSpaces()).map(({id,name,profileId,profileName}) =>
      ({id, name:name ?? "", profileId, profileName}))
  };
  if (q.op === "create") {
    if (typeof ego.createProfile !== "function" || !inventory.length || matching(inventory,q.name).length) throw Error();
    await ego.createProfile(q.name);
    const found = matching(await profiles(),q.name);
    if (found.length !== 1 || !found[0].id || found[0].name !== q.name ||
        inventory.some(p => p.id === found[0].id)) throw Error();
    return {id:found[0].id};
  }
  const profilesFound = matching(inventory,q.profile_name);
  if (q.op !== "space" || q.profile_id === "Default" || profilesFound.length !== 1 ||
      profilesFound[0].id !== q.profile_id || profilesFound[0].name !== q.profile_name) throw Error();
  const before = matching(await listTaskSpaces(), q.name);
  const task = before.length ? null : await createTaskSpace(q.name, {profileId:q.profile_id});
  const found = matching(await listTaskSpaces(), q.name);
  if (found.length !== 1 || found[0].name !== q.name || found[0].profileId !== q.profile_id ||
      found[0].profileName !== q.profile_name || found[0].id !== (task?.spaceId ?? before[0].id)) throw Error();
  return {id:found[0].id, action:task ? "created" : "reused"};
}
try { answer(await provision()); } catch { answer({error:true}); }

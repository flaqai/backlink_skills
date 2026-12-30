// Public research only. No user input, authentication, form or write operations.
const fs = await import("node:fs");
const active = () => { if (fs.existsSync(q.stop)) throw Error("stopped"); };
const spaces = async () => (await listTaskSpaces()).filter(s => s.name === q.name);
async function readPublic() {
  active();
  const matches = (await profiles()).filter(p => p.name.trim().toLowerCase() === q.profileName.toLowerCase());
  if (q.profile === "Default" || q.profileName !== "SPD-Ego-Scout" || matches.length !== 1 ||
      matches[0].id !== q.profile || matches[0].name !== q.profileName) throw Error();
  const check = (rows,id) => {
    if (!id || rows.length !== 1 || rows[0].id !== id || rows[0].ownership !== "agent" ||
        rows[0].profileId !== q.profile || rows[0].profileName !== q.profileName) throw Error();
  };
  const before = await spaces();
  if (q.spaceId) check(before,q.spaceId);
  else if (before.length) throw Error();
  active();
  const task = q.spaceId ? await useTaskSpace(q.spaceId) : await createTaskSpace(q.name,{profileId:q.profile});
  check(await spaces(), task.spaceId);
  if (q.spaceId && q.spaceId !== task.spaceId) throw Error();
  const tabs = await task.tabs();
  if (tabs.length !== 1 || tabs[0].label !== "p1" || tabs[0].openedBy !== "agent") throw Error();
  const page = task.page("p1");
  const scope = {profileId:q.profile,spaceId:task.spaceId,name:q.name};
  try {
    active();
    await page.goto(q.url);
    active();
    check(await spaces(),task.spaceId);
    if (await page.url() !== q.url) throw Error();
    const info = await page.evaluate(() => ({
      text:document.body.innerText.slice(0,3000),
      links:[...document.links].filter(a=>a.origin===location.origin && !a.search &&
        /submit|add.tool|pricing/i.test(a.href)).slice(0,8).map(a=>a.href.slice(0,500))
    }));
    active();
    return {...scope, ...info};
  } catch { return {...scope, text:"",links:[],unavailable:true}; }
}
try { console.log("CNB_BIND="+JSON.stringify(await readPublic())); }
catch { console.log('CNB_BIND={"error":true}'); }

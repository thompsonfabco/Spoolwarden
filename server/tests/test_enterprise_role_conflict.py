"""Hidden Production overrides through the editor, authorized helper, and new database reads."""
import asyncio
import json
import pytest
import subprocess
from types import SimpleNamespace
from test_enterprise_root_proof_and_files import enterprise_env, _sealed_admin, _call
from spoolwarden.setup_console.enterprise import routes_roles as routes
from spoolwarden.setup_page import Refused

# Node script: runs the role editor without a browser, changes a grant, prints what it saves
EDITOR=r"""
const fs=require("fs"), assert=require("assert");
const data=JSON.parse(fs.readFileSync(0,"utf8"));
const src=fs.readFileSync("spoolwarden/setup_static/setup_enterprise_users.js","utf8");
const controls=new Map(), buttons=[];
globalThis.SW={t:k=>k,empty:()=>({}),btn:(k,b)=>{if(k==="ent_role_save")buttons.push(b.run);return b;},
  segmented:({name})=>({addEventListener:(kind,fn)=>controls.set(name,fn)})};
const run=new Function("h","boxFor","secretSlot","change",src.replace(/^import .*;$/gm,"").replace("export function entUsersPanel","function entUsersPanel")+"\nreturn entUsersPanel;");
const posts=[];
run(()=>({}),()=>({}),()=>({}),(_,path,body)=>posts.push({path,body}))(data,{replaceChildren(){}});
assert(![...controls.keys()].some(k=>k.includes("production")));
const name="fn-crew-printers-printers.manage";
controls.get(name)({target:{name,value:"RO"}});
assert.equal(buttons.length,1);
buttons[0]();
assert.equal(posts.length,1);
assert.equal(posts[0].path,"enterprise/roles");
console.log(JSON.stringify(posts[0].body));
"""

@pytest.fixture
def editor(enterprise_env, pg_role_conn):
    token, _ = _sealed_admin()
    notices = []

    async def helper(payload):
        op, fields = payload["op"], dict(payload)
        del fields["op"]
        result = _call(op, token, **fields)
        if not result["ok"]:
            raise Refused(result["status"], result["error"])
        return result

    ctx = SimpleNamespace(page=SimpleNamespace(_helper=helper, audit=lambda *args: None),
                          emit=lambda *args: notices.append(args))
    req = SimpleNamespace(state=SimpleNamespace(enterprise_user={"role": "administrator"}))

    def save(**body):
        return asyncio.run(routes.roles_upsert(ctx, req, body))

    def read():
        data = asyncio.run(routes.roles_list(ctx, req, {}))
        assert "production" not in data["sections"]
        return next(row for row in data["roles"] if row["id"] == "crew"), data["sections"]

    def events():
        with pg_role_conn("sw_owner") as conn:
            return conn.execute("SELECT id FROM audit.event WHERE kind='enterprise.role_changed' "
                                "ORDER BY id").fetchall(), tuple(notices)

    def direct(action, **fields):
        result = _call("enterprise_role_op", token, action=action, id="crew", **fields)
        assert result["ok"], result.get("error")

    save(id="crew", name="Crew", sections={}, functions={"production.gateway.manage": 2})
    def listed():
        return asyncio.run(routes.roles_list(ctx, req, {}))["roles"]

    return SimpleNamespace(save=save, read=read, events=events, direct=direct, listed=listed)


def submission(editor):
    role, sections = editor.read()
    data = json.dumps(dict(roles=[role], sections=sections))
    result = subprocess.run(["node", "-e", EDITOR], input=data, text=True,
                            stdout=subprocess.PIPE, timeout=15, check=True)
    return json.loads(result.stdout)


@pytest.mark.parametrize("change", ["hidden", "visible", "deleted", "recreated", "missing"])
def test_stale_role(editor, change):
    body = submission(editor)
    assert body["functions"]["production.gateway.manage"] == "RW"
    if change == "hidden":
        editor.direct("update", functions={"production.gateway.manage": 0})
    elif change == "visible":
        editor.direct("update", name="Other")
    elif change == "missing":
        body.pop("baseline", None)
    else:
        editor.direct("delete")
        if change == "recreated":
            editor.direct("create", name="Crew", sections={}, functions={"production.gateway.manage": 2})
    before = editor.events()
    with pytest.raises(Refused) as conflict:
        editor.save(**body)
    assert conflict.value.status == 409
    assert editor.events() == before
    if change == "deleted":
        from spoolwarden.enterprise import rbac
        assert rbac.get_role("crew") is None
        return
    current, _ = editor.read()
    assert current["functions"].get("printers.manage", 0) == 0
    assert current["name"] == ("Other" if change == "visible" else "Crew")
    assert current["functions"]["production.gateway.manage"] == (0 if change == "hidden" else 2)
    assert editor.save(**submission(editor))["ok"]
    fresh, _ = editor.read()
    assert fresh["functions"]["printers.manage"] == 1
    assert fresh["functions"]["production.gateway.manage"] == current["functions"]["production.gateway.manage"]


def test_every_builtin_role_is_refused_in_plain_words(editor):
    from spoolwarden.enterprise import rbac

    builtin_ids = [*rbac.BUILTIN_ROLES, *rbac.DEVICE_ROLES]
    assert len(builtin_ids) == 11
    stored = editor.listed()
    assert {row["id"] for row in stored if row["builtin"]} == set(builtin_ids)
    before = editor.events()
    # by id, as a card posts it, and by a name that yields a built-in id, as the Add role dialog posts it
    for role_id, body in [*((rid, {"id": rid, "name": rid}) for rid in builtin_ids), ("operator", {"name": "Operator"})]:
        with pytest.raises(Refused) as refused:
            editor.save(**body, sections={}, functions={})
        assert refused.value.status == 400
        assert refused.value.message == f"built-in role {role_id!r} cannot be changed; make a custom role instead"
    assert editor.events() == before and editor.listed() == stored
    crew, _ = editor.read()
    assert editor.save(id="crew", name="Night crew", sections={}, baseline=crew["baseline"])["ok"]
    assert editor.read()[0]["name"] == "Night crew"


def test_preserve_omitted_clear_explicit_and_isolate_roles(editor):
    before, _ = editor.read()
    assert editor.save(id="peer", name="Peer", sections={}, functions={})["ok"]
    assert editor.save(id="crew", name="New", sections={}, baseline=before["baseline"])["ok"]
    current, _ = editor.read()
    assert current["functions"]["production.gateway.manage"] == 2
    assert editor.save(id="crew", name="New", sections={}, functions={}, baseline=current["baseline"])["ok"]
    assert editor.read()[0]["functions"]["production.gateway.manage"] == 0


def test_concurrent_editors_only_one_commits(editor):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    left, right = editor.read()[0], editor.read()[0]
    assert left["baseline"] == right["baseline"]
    start = Barrier(2)
    before, notices = editor.events()

    def submit(role, name):
        start.wait(timeout=10)
        try:
            assert editor.save(id=role["id"], name=name, sections={}, baseline=role["baseline"])["ok"]
        except Refused as conflict:
            assert conflict.status == 409
            return None
        return name

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(submit, [left, right], ["Left", "Right"]))
    winner, = [result for result in results if result]
    assert editor.read()[0]["name"] == winner
    after, emitted = editor.events()
    assert len(after) == len(before) + 1
    assert len(emitted) == len(notices) + 1

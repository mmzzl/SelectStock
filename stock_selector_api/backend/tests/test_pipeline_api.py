"""流水线后台配置接口单测：菜单/权限 + 草稿 CRUD + 校验 + 试运行 + apply 八步 + 原子写真源。

对应设计 §10 的 4/5/7/8/9/10。测试用临时真源路径，绝不碰仓库 config/pipeline_active.json。
"""
import json
import uuid
from pathlib import Path

import pytest

from repositories import pipeline_defs_repo
from services import pipeline_service as svc


def _steps(valid=True):
    steps = [
        {"name": "preflight", "action": "preflight", "on_fail": "halt"},
        {"name": "place", "action": "place", "params": {"intent": "condition_order"},
         "on_success": "verify"},
        {"name": "verify", "action": "read_orders", "params": {"assert": ["code", "price"]}},
        {"name": "report", "action": "report"},
    ]
    if not valid:
        # 删掉回读 → build 拒绝（前端伪造 steps 场景）
        steps = [s for s in steps if s["action"] != "read_orders"]
        steps[1]["on_success"] = "report"
    return steps


def _body(name=None, valid=True):
    return {"name": name or ("PL" + uuid.uuid4().hex[:6]), "remark": "单测",
            "dry_run": True, "steps": _steps(valid)}


@pytest.fixture(autouse=True)
async def _clean(monkeypatch, tmp_path):
    from repositories import pipeline_defs_repo

    # 真源重定向到临时目录（含 backup），不污染仓库 config/
    monkeypatch.setattr(svc.settings, "pipeline_active_file",
                        str(tmp_path / "config" / "pipeline_active.json"))
    monkeypatch.setattr(svc, "_notify_applied", lambda *a, **k: None)
    await pipeline_defs_repo._delete_from("pipeline_definitions", {})
    yield
    await pipeline_defs_repo._delete_from("pipeline_definitions", {})


def _password(correct=True):
    """apply 需要当前密码：service 现查库校验，测试环境 admin/admin123。"""
    return "admin123" if correct else "wrong"


async def test_seed_registers_permissions_and_menu(client, admin_headers):
    codes = [p["code"] for m in (await client.get("/api/v1/sys/permissions/tree",
                                                  headers=admin_headers)).json()["data"]
             for f in m["features"] for p in f["permissions"]]
    assert {"pipeline:list", "pipeline:create", "pipeline:update", "pipeline:delete",
            "pipeline:dry_run", "pipeline:apply"} <= set(codes)
    menus = (await client.get("/api/v1/sys/menus/tree", headers=admin_headers)).json()["data"]

    def flat(node):
        yield node
        for c in node.get("children") or []:
            yield from flat(c)
    assert "#/pipelines" in [m["path"] for node in menus for m in flat(node)]


async def test_options_and_crud_over_http(client, admin_headers):
    opt = (await client.get("/api/v1/pipelines/options", headers=admin_headers)).json()["data"]
    assert "place" in opt["actions"] and "read_orders" in opt["actions"]
    assert opt["params_meta"]["cancel"]["target"]["choices"] == ["rest", "invalid"]

    r = await client.post("/api/v1/pipelines", json=_body(), headers=admin_headers)
    assert r.status_code == 200, r.text
    row = r.json()["data"]
    assert row["validate_ok"] is True and len(row["steps"]) == 4

    r = await client.post("/api/v1/pipelines", json=_body(valid=False), headers=admin_headers)
    assert r.status_code == 422, r.text          # 伪造 steps（删回读）→ 服务端拒存
    assert "回读" in r.json()["message"]

    detail = (await client.get(f"/api/v1/pipelines/{row['id']}", headers=admin_headers)).json()["data"]
    assert detail["steps"][0]["name"] == "preflight"

    r = await client.put(f"/api/v1/pipelines/{row['id']}", json=_body(name="改名"),
                         headers=admin_headers)
    assert r.status_code == 200, r.text
    detail = (await client.get(f"/api/v1/pipelines/{row['id']}", headers=admin_headers)).json()["data"]
    assert detail["name"] == "改名" and len(detail["history"]) == 1   # 旧版本留档

    assert (await client.delete(f"/api/v1/pipelines/{row['id']}", headers=admin_headers)).status_code == 200


async def test_apply_gate_order_and_atomic_write(client, admin_headers, monkeypatch, tmp_path):
    r = await client.post("/api/v1/pipelines", json=_body(), headers=admin_headers)
    pid = r.json()["data"]["id"]
    path = Path(svc.active_path())

    # 1) 未确认
    r = await client.post(f"/api/v1/pipelines/{pid}/apply",
                          json={"confirm": False, "password_current": "admin123"},
                          headers=admin_headers)
    assert r.status_code == 422 and not path.exists()

    # 2) 未试运行
    r = await client.post(f"/api/v1/pipelines/{pid}/apply",
                          json={"confirm": True, "password_current": _password()},
                          headers=admin_headers)
    assert r.status_code == 422 and "试运行" in r.json()["message"] and not path.exists()

    # 3) 试运行 → 落 last_dry_run_ok
    r = await client.post(f"/api/v1/pipelines/{pid}/dry-run", headers=admin_headers)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["events"][0]["step"] == "preflight"
    assert not path.exists()                    # 试运行绝不写真源

    # 4) 真机闸门：recipe 未校准 → 应用被拒
    await pipeline_defs_repo.update(pid, {"dry_run": False})
    r = await client.post(f"/api/v1/pipelines/{pid}/apply",
                          json={"confirm": True, "password_current": "admin123"},
                          headers=admin_headers)
    assert r.status_code == 422 and "recipe" in r.json()["message"] and not path.exists()

    # 5) 密码错误 → 403
    await pipeline_defs_repo.update(pid, {"dry_run": True})
    r = await client.post(f"/api/v1/pipelines/{pid}/apply",
                          json={"confirm": True, "password_current": _password(correct=False)},
                          headers=admin_headers)
    assert r.status_code == 403 and not path.exists()

    # 6) 应用成功：真源字段完整 + 排他 + 审计
    r = await client.post(f"/api/v1/pipelines/{pid}/apply",
                          json={"confirm": True, "password_current": "admin123"},
                          headers=admin_headers)
    assert r.status_code == 200, r.text
    assert path.is_file()
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["definition_id"] == pid and payload["source"] == "admin"
    assert payload["dry_run"] is True and payload["applied_by"] == "admin"
    assert len(payload["steps"]) == 4
    assert not path.with_suffix(".json.tmp").exists()   # tmp 已被 os.replace

    active = (await client.get("/api/v1/pipelines/active", headers=admin_headers)).json()["data"]
    assert active["definition_id"] == pid

    # 7) 再建一条并应用 → 排他切换 + 备份旧真源
    r2 = await client.post("/api/v1/pipelines", json=_body(), headers=admin_headers)
    pid2 = r2.json()["data"]["id"]
    await client.post(f"/api/v1/pipelines/{pid2}/dry-run", headers=admin_headers)
    r = await client.post(f"/api/v1/pipelines/{pid2}/apply",
                          json={"confirm": True, "password_current": "admin123"},
                          headers=admin_headers)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["backed_up"] is True
    assert list((path.parent / "backup").glob("pipeline_active_*.json"))
    rows = (await client.get("/api/v1/pipelines", headers=admin_headers)).json()["data"]["items"]
    active_rows = [x for x in rows if x["is_active"]]
    assert len(active_rows) == 1 and active_rows[0]["id"] == pid2


async def test_kill_gate_blocks_live_apply(client, admin_headers, monkeypatch, tmp_path):
    """总闸拉响时真机配置应用不了（草稿能存）——设计 §10.4 / §8 护栏 2。"""
    from stock_selector.broker import DEFAULT_KILL_FILE

    kill = Path(DEFAULT_KILL_FILE)
    kill.parent.mkdir(parents=True, exist_ok=True)
    kill.touch()
    try:
        r = await client.post("/api/v1/pipelines", json=_body(), headers=admin_headers)
        assert r.status_code == 200            # 草稿能存
        pid = r.json()["data"]["id"]
        await pipeline_defs_repo.update(pid, {"dry_run": False})
        await client.post(f"/api/v1/pipelines/{pid}/dry-run", headers=admin_headers)
        r = await client.post(f"/api/v1/pipelines/{pid}/apply",
                              json={"confirm": True, "password_current": "admin123"},
                              headers=admin_headers)
        assert r.status_code == 422 and "总闸" in r.json()["message"]
        assert not Path(svc.active_path()).exists()
    finally:
        kill.unlink(missing_ok=True)


async def test_seed_is_idempotent(client, admin_headers):
    """已有库重复 seed 不重复插入权限/菜单——设计 §10.9。"""
    from db.seed import seed_all

    before = (await client.get("/api/v1/sys/permissions/tree", headers=admin_headers)).json()["data"]
    await seed_all()
    after = (await client.get("/api/v1/sys/permissions/tree", headers=admin_headers)).json()["data"]

    def codes(tree):
        return [p["code"] for m in tree for f in m["features"] for p in f["permissions"]]
    assert codes(before) == codes(after)
    assert codes(after).count("pipeline:apply") == 1


async def test_validate_and_validate_draft(client, admin_headers):
    v = (await client.post("/api/v1/pipelines/validate-draft",
                           json=_body(), headers=admin_headers)).json()["data"]
    assert v["ok"] is True
    v = (await client.post("/api/v1/pipelines/validate-draft",
                           json=_body(valid=False), headers=admin_headers)).json()["data"]
    assert v["ok"] is False and v["errors"]

    r = await client.post("/api/v1/pipelines", json=_body(), headers=admin_headers)
    pid = r.json()["data"]["id"]
    v = (await client.post(f"/api/v1/pipelines/{pid}/validate", headers=admin_headers)).json()["data"]
    assert v["ok"] is True


async def test_non_superuser_denied(client, admin_headers):
    # 造一个只读用户登录，验证所有写接口对非超管 403（角色硬卡）
    from repositories import users
    from core import security
    from tests.helpers import login_with_captcha

    exists = await users._find_one({"username": "pl_readonly"})
    if not exists:
        await users.create({"username": "pl_readonly", "password_hash": security.hash_password("Ro123456"),
                            "display_name": "只读", "email": "", "is_active": True,
                            "is_superuser": False})
    r = await login_with_captcha(client, "pl_readonly", "Ro123456")
    assert r.status_code == 200, r.text
    headers = {"Authorization": f"Bearer {r.json()['data']['access_token']}"}
    for method, path in [("GET", "/api/v1/pipelines"), ("POST", "/api/v1/pipelines"),
                         ("GET", "/api/v1/pipelines/options")]:
        resp = await client.request(method, path, headers=headers)
        assert resp.status_code == 403, (method, path, resp.text)

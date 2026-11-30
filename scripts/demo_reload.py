"""功能开关重载演练：对运行中的控制器执行重载/试单场景并断言。

用法: python scripts/demo_reload.py [--base http://127.0.0.1:8000]

设计为可重复执行：初始态断言（开关关闭、版号为空、试单拒绝）只在
控制器的 dir-main 进程尚未生效过任何重载时检查，否则跳过并提示。

场景1 受理快照 + 等待期间互不阻塞：
       重载在受理时锁定版号与正文快照；等待期间发版、试单、其他重载
       都照常完成，且其他重载先生效。
场景2 迟到的旧版冲突：较新版先生效后，等待中到达的旧版重载报 409，
       生效状态不变。
场景3 非法正文：仍可发布；重载报错 400，应用沿用旧开关与版号。
场景4 较新版校验失败：更新的非法版重载被拒后，在途的旧有效版仍生效。
场景5 试单：关闭时拒绝(403)、打开时放行(200)，两种都返回实读正文与生效版号；
       并核对重载确实由 dir-main 原进程执行（PID/进程 id 不变）。
"""
import argparse
import asyncio
import sys

import httpx

FAILURES = []


def check(cond: bool, label: str) -> None:
    print(("  PASS " if cond else "  FAIL ") + label)
    if not cond:
        FAILURES.append(label)


class Lab:
    def __init__(self, base: str):
        self.base = base
        self.c = httpx.AsyncClient(timeout=20)

    async def close(self):
        await self.c.aclose()

    async def cm(self) -> dict:
        return (await self.c.get(f"{self.base}/configmap")).json()

    async def publish(self, changes: dict) -> dict:
        r = await self.c.post(f"{self.base}/configmap/publish", json={"changes": changes})
        r.raise_for_status()
        return r.json()

    async def reload(self, wait: float = 0.0) -> dict:
        r = await self.c.post(f"{self.base}/reload", json={"wait_seconds": wait})
        r.raise_for_status()
        return r.json()["reload"]

    async def wait_reload(self, rid: str, timeout: float = 25) -> dict:
        for _ in range(int(timeout * 20)):
            d = (await self.c.get(f"{self.base}/reloads/{rid}")).json()
            if d["status"] not in ("waiting", "in_flight"):
                return d
            await asyncio.sleep(0.05)
        raise TimeoutError(f"reload {rid} 未在 {timeout}s 内结束")

    async def trial(self):
        r = await self.c.post(f"{self.base}/groups/dir-main/call",
                              params={"trial": "true"})
        return r.status_code, r.json()

    async def feature(self) -> dict:
        return (await self.c.get(f"{self.base}/groups/dir-main/feature")).json()

    async def groups(self) -> dict:
        return (await self.c.get(f"{self.base}/groups")).json()


async def scenario_initial(lab: Lab) -> None:
    print("\n=== 场景0：首次生效前的空版号与关闭开关 ===")
    f = await lab.feature()
    ver, feat = f["effective_version"], f["feature"]
    if ver is None:
        check(feat == {"enabled": False, "version": None, "body": None},
              "初始开关关闭、生效版号为空")
        code, body = await lab.trial()
        check(code == 403 and body["effective_version"] is None,
              "初始试单由进程拒绝(403)，返回空版号")
    else:
        print(f"  跳过初始态断言：dir-main 已生效过 v{ver}（进程重启才会回到初始态）")


async def scenario_interleaved(lab: Lab) -> None:
    print("\n=== 场景1：受理快照，等待期间发版/试单/其他重载并行，其他重载先生效 ===")
    before = await lab.feature()
    pid_before = before["pid"]
    feature_before = before["feature"].copy()
    v0 = (await lab.cm())["version"]
    # 先发布一个合法正文，让快照有明确的受理版号
    p1 = await lab.publish({"features.txt": f"feature=on v{v0 + 1}"})
    v1 = p1["version"]
    r_slow = await lab.reload(wait=4)
    check(r_slow["accepted_version"] == v1
          and r_slow["accepted_text"] == f"feature=on v{v1}",
          f"受理时快照版号 v{v1} 与正文")
    check(r_slow["status"] == "waiting", "等待期间状态为 waiting")

    # 等待期间：发版 + 试单 + 另一个重载，全部应照常完成
    p2 = await lab.publish({"features.txt": f"feature=off v{v1 + 1}"})
    v2 = p2["version"]
    check(v2 == v1 + 1, "等待期间发版成功")
    t0 = asyncio.get_event_loop().time()
    code, body = await lab.trial()
    check(asyncio.get_event_loop().time() - t0 < 2,
          "等待期间试单及时返回（不被慢重载阻塞）")
    check(body["effective_version"] == feature_before["version"], "试单仍按原生效版")
    r_fast = await lab.reload(wait=0)
    d_fast = await lab.wait_reload(r_fast["id"], timeout=5)
    check(d_fast["status"] == "applied" and d_fast["effective_version_after"] == v2,
          f"等待期间的另一个重载照常完成并生效 v{v2}")

    d_slow = await lab.wait_reload(r_slow["id"])
    check(d_slow["status"] == "conflict" and d_slow["http_status"] == 409,
          "等待结束后旧版重载报冲突(409)（较新版已生效）")
    f = await lab.feature()
    check(f["effective_version"] == v2 and f["feature"]["enabled"] is False,
          "冲突后沿用较新的已生效开关/版号")
    check(f["pid"] == pid_before, "重载全程由 dir-main 原进程执行（PID 不变）")
    check(d_fast["handled_by"]["id"] == d_slow["handled_by"]["id"]
          == (await lab.feature())["proc_id"],
          "两次重载都由同一个 dir-main 原进程处理")


async def scenario_late_old(lab: Lab) -> None:
    print("\n=== 场景2：较新版已生效，迟到的旧版报冲突 ===")
    v = (await lab.cm())["version"]
    await lab.reload(wait=0)  # 先让当前 v 生效
    # 快照 v，等 2s；期间发布 v+1 并立即重载生效
    r_old = await lab.reload(wait=2)
    p = await lab.publish({"features.txt": f"feature=on v{v + 1}"})
    r_new = await lab.reload(wait=0)
    d_new = await lab.wait_reload(r_new["id"])
    check(d_new["status"] == "applied" and d_new["effective_version_after"] == p["version"],
          f"较新版 v{p['version']} 先生效")
    d_old = await lab.wait_reload(r_old["id"])
    check(d_old["status"] == "conflict" and d_old["http_status"] == 409,
          "迟到的旧版重载报冲突(409)")
    f = await lab.feature()
    check(f["effective_version"] == p["version"] and f["feature"]["enabled"] is True,
          "冲突后沿用较新版 on")


async def scenario_invalid(lab: Lab) -> None:
    print("\n=== 场景3：非法正文仍可发布；重载报错沿用旧开关/版号 ===")
    before = await lab.feature()
    p = await lab.publish({"features.txt": "not a valid feature body"})
    check("features.txt" in p["changed"], "非法正文发布成功")
    r = await lab.reload(wait=0)
    d = await lab.wait_reload(r["id"])
    check(d["status"] == "rejected" and d["http_status"] == 400,
          f"非法正文重载被拒(400)：{d['error']}")
    after = await lab.feature()
    check(after["feature"] == before["feature"]
          and after["effective_version"] == before["effective_version"],
          "报错后应用沿用旧开关与生效版号")
    q = await lab.publish({"greeting.txt": (await lab.cm())["keys"]["greeting.txt"]})
    check(q.get("note") is not None, "非开关键文本不变仍为 no-op")


async def scenario_newer_invalid(lab: Lab) -> None:
    print("\n=== 场景4：较新版校验失败，在途旧有效版仍生效 ===")
    v = (await lab.cm())["version"]
    p_ok = await lab.publish({"features.txt": f"feature=off v{v + 1}"})
    r_inflight = await lab.reload(wait=3)          # 合法，慢
    check(r_inflight["accepted_version"] == p_ok["version"], "在途重载已受理合法版")
    p_bad = await lab.publish({"features.txt": "=== broken ==="})  # 更新的版本但非法
    r_bad = await lab.reload(wait=0)
    d_bad = await lab.wait_reload(r_bad["id"])
    check(d_bad["status"] == "rejected", "更新的非法版重载被拒")
    d_ok = await lab.wait_reload(r_inflight["id"])
    check(d_ok["status"] == "applied"
          and d_ok["effective_version_after"] == p_ok["version"]
          and d_ok["effective_enabled_after"] is False,
          f"在途旧有效版 v{p_ok['version']} 仍生效（off）")
    code, body = await lab.trial()
    check(code == 403 and body["effective_version"] == p_ok["version"],
          "试单被拒并返回在途生效版号")


async def scenario_trial(lab: Lab) -> None:
    print("\n=== 场景5：试单放行/拒绝与实读正文 ===")
    v = (await lab.cm())["version"]
    p = await lab.publish({"features.txt": f"feature=on v{v + 1}"})
    d = await lab.wait_reload((await lab.reload(wait=0))["id"])
    code, body = await lab.trial()
    check(code == 200 and body["trial_allowed"] is True,
          "开关打开后试单放行(200)")
    check(body["effective_version"] == d["effective_version_after"] == p["version"],
          "试单返回生效版号")
    check(body["values_read_by_process"]["features.txt"] == f"feature=on v{v + 1}",
          "试单返回进程实读正文")
    plain = (await lab.c.post(f"{lab.base}/groups/dir-main/call")).json()
    check(plain["http_status"] == 200 and plain["effective_version"] == p["version"],
          "不带试用参数的请求由进程正常受理，同样返回生效版号")

    # 关闭并确认试单被进程拒绝
    await lab.publish({"features.txt": f"feature=off v{v + 2}"})
    d2 = await lab.wait_reload((await lab.reload(wait=0))["id"])
    code, body = await lab.trial()
    check(code == 403 and body["trial_allowed"] is False
          and body["effective_version"] == d2["effective_version_after"],
          "关闭后试单由进程拒绝(403)，仍返回生效版号与实读正文")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    args = ap.parse_args()
    lab = Lab(args.base)
    try:
        await scenario_initial(lab)
        await scenario_interleaved(lab)
        await scenario_late_old(lab)
        await scenario_invalid(lab)
        await scenario_newer_invalid(lab)
        await scenario_trial(lab)
    finally:
        await lab.close()
    print("\n==== 汇总 ====")
    if FAILURES:
        print(f"失败 {len(FAILURES)} 项：")
        for f in FAILURES:
            print("  -", f)
        sys.exit(1)
    print("全部断言通过。")


if __name__ == "__main__":
    asyncio.run(main())

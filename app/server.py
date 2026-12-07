"""Flask 应用：分式方程批阅网页。

页面：
  /            学生首页（选题、开始/继续作答）
  /teacher     教师页（出题、查看作答）
  /attempt/<id>  作答/演算页（已交卷或 ?readonly=1 时只读）

API：见各路由。所有演算草稿实时写入 SQLite，可随时恢复。
"""
from __future__ import annotations

import functools
import json
import os
from fractions import Fraction

from flask import Flask, abort, jsonify, render_template, request

from .db import DB, dumps_poly, loads
from . import mathcore as mc

# 演算树按「线性段」分页：每个段最多这么多个连续的改写步骤。
# 分支（一个节点有两个分类子节点）处自然分段，各支从新段开始。
SEGMENT_SIZE = 40
# 旧的 /tree 嵌套视图只在较浅的树上保留，避免 JSON 嵌套过深。
LEGACY_TREE_MAX_DEPTH = 150


def create_app(db_path=None):
    db_path = db_path or os.environ.get("DB_PATH") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "app.db")
    app = Flask(__name__)
    db = DB(db_path)
    app.config["DB"] = db

    # ------------------------------------------------------------ 工具

    def api(view):
        """统一异常处理：ParseError/用户输入问题 -> 400 JSON。"""
        @functools.wraps(view)
        def wrapper(*args, **kwargs):
            try:
                return view(*args, **kwargs)
            except mc.ParseError as e:
                return jsonify({"error": str(e)}), 400
            except ValueError as e:
                return jsonify({"error": str(e)}), 400
        return wrapper

    def kind_of(node):
        if node["parent_id"] is None:
            return "root"
        return "split" if node["cond_type"] else "rewrite"

    def polys_of(node):
        return (mc.poly_from_json(loads(node["p_json"])),
                mc.poly_from_json(loads(node["q_json"])))

    def children_map(nodes):
        ch = {}
        for n in nodes.values():
            ch.setdefault(n["parent_id"], []).append(n["id"])
        for ids in ch.values():
            ids.sort()
        return ch

    def subtree_ids(ch, nid):
        out, stack = [], [nid]
        seen = set()
        while stack:
            cur = stack.pop()
            if cur in seen:          # 防御损坏数据造成的环
                continue
            seen.add(cur)
            out.append(cur)
            stack.extend(ch.get(cur, []))
        return out

    def path_ids(nodes, nid):
        """从根到 nid 的 id 序列（含两端）。用显式循环，不递归。"""
        out = []
        cur = nodes[nid]
        seen = set()
        while cur is not None:
            if cur["id"] in seen:
                raise ValueError("演算树数据损坏：检测到循环引用")
            seen.add(cur["id"])
            out.append(cur["id"])
            parent_id = cur["parent_id"]
            cur = nodes[parent_id] if parent_id is not None else None
        out.reverse()
        return out

    def path_conds(nodes, nid):
        """本支沿途条件（用于解集比较）。

        依次收集所有「非空」的分界条件，结果与收集顺序无关：
        comparison_domain 会先合并 eq 值、再合并 neq 值。用显式循环
        而不是递归/回溯，长分支（1100 步）也不会触发 Python 递归上限。
        """
        conds = []
        for pid in path_ids(nodes, nid):
            n = nodes[pid]
            if n["cond_type"]:
                conds.append((n["cond_type"], Fraction(n["cond_value"])))
        return conds

    def load_attempt(aid):
        attempt = db.get_attempt(aid)
        if not attempt:
            abort(404)
        problem = db.get_problem(attempt["problem_id"])
        nodes = db.get_nodes(aid)
        return attempt, problem, nodes

    def require_editable(attempt):
        if attempt["submitted"]:
            raise ValueError("该作答已交卷，不能再修改")

    def get_node(nodes, nid):
        if nid not in nodes:
            abort(404)
        return nodes[nid]

    # ------------------------------------------------- 失效级联与重判

    def after_equation_change(nodes, ch, nid):
        """节点 nid 的等式刚被修改（或被上游镜像）：让受影响的旧判定失效。

        - 直接改写子节点：其「与父节点一致」的判定失效 -> stale；
        - 两个分类子节点：等式随父节点镜像更新，并继续处理其子树；
        - 其余更深节点的判定不依赖 nid 的等式，不受影响。

        用显式栈遍历，避免很深的分类树触发 Python 递归上限。
        """
        stack = [nid]
        seen = set()
        while stack:
            cur = stack.pop()
            if cur in seen:          # 防御损坏数据造成的环
                continue
            seen.add(cur)
            kids = ch.get(cur, [])
            if len(kids) == 1:
                kid = kids[0]
                if nodes[kid]["step_status"] != "stale":
                    db.update_node(kid, step_status="stale")
                    nodes[kid]["step_status"] = "stale"
            elif len(kids) == 2:
                src = nodes[cur]
                for kid in kids:
                    db.update_node(kid, p_json=src["p_json"], q_json=src["q_json"])
                    nodes[kid]["p_json"] = src["p_json"]
                    nodes[kid]["q_json"] = src["q_json"]
                    if not ch.get(kid) and nodes[kid]["leaf_status"]:
                        db.update_node(kid, leaf_status="stale")
                        nodes[kid]["leaf_status"] = "stale"
                    stack.append(kid)

    def stale_whole_subtree(nodes, ch, nid):
        """分界值改变后，子树内所有改写判定与末支答案全部失效。"""
        for did in subtree_ids(ch, nid):
            n = nodes[did]
            if kind_of(n) == "rewrite" and n["step_status"] != "stale":
                db.update_node(did, step_status="stale")
                n["step_status"] = "stale"
            if not ch.get(did) and n["leaf_status"]:
                db.update_node(did, leaf_status="stale")
                n["leaf_status"] = "stale"

    def revalidate_node(nodes, ch, q_orig, nid):
        """就地重判一个节点（失效的改写判定和/或末支答案）。"""
        n = nodes[nid]
        done = []
        if kind_of(n) == "rewrite" and n["step_status"] == "stale":
            parent = nodes[n["parent_id"]]
            if kind_of(parent) == "rewrite" and parent["step_status"] != "valid":
                raise ValueError("请先重判并修正更上游的步骤")
            conds = path_conds(nodes, nid)
            ok, msg = mc.check_step(q_orig, conds, *polys_of(parent), *polys_of(n))
            db.update_node(nid, step_status="valid" if ok else "invalid",
                           step_message=msg)
            n["step_status"] = "valid" if ok else "invalid"
            n["step_message"] = msg
            done.append("本步变形")
        if not ch.get(nid) and n["leaf_status"] == "stale":
            if n["step_status"] != "valid":
                raise ValueError("请先使本步变形判定通过，再重判答案")
            ans = loads(n["leaf_answer_json"])
            conds = path_conds(nodes, nid)
            ok, msg = mc.check_leaf_answer(
                q_orig, conds, *polys_of(n), ans["type"],
                [Fraction(v) for v in ans["values"]])
            db.update_node(nid, leaf_status="correct" if ok else "incorrect",
                           leaf_message=msg)
            n["leaf_status"] = "correct" if ok else "incorrect"
            n["leaf_message"] = msg
            done.append("末支答案")
        if not done:
            raise ValueError("该节点没有需要重判的内容")
        return "、".join(done) + "已重判"

    # ------------------------------------------------- 树视图

    def node_view(nodes, ch, q_orig, nid):
        return node_view_limited(nodes, ch, q_orig, nid, 0)

    def node_view_limited(nodes, ch, q_orig, nid, depth):
        n = nodes[nid]
        p, q = polys_of(n)
        conds = path_conds(nodes, nid)
        domain = mc.comparison_domain(q_orig, conds)
        kids = ch.get(nid, [])
        cond_text = None
        if n["cond_type"]:
            sign = "=" if n["cond_type"] == "eq" else "≠"
            cond_text = f"x {sign} {mc.fmt_frac(Fraction(n['cond_value']))}"
        split_value = None
        if len(kids) == 2 and nodes[kids[0]]["cond_value"] is not None:
            split_value = mc.fmt_frac(Fraction(nodes[kids[0]]["cond_value"]))
        if depth > LEGACY_TREE_MAX_DEPTH:
            children = []
            truncated = True
        else:
            children = [node_view_limited(nodes, ch, q_orig, k, depth + 1)
                        for k in kids]
            truncated = False
        return {
            "id": nid,
            "parent_id": n["parent_id"],
            "kind": kind_of(n),
            "cond_text": cond_text,
            "split_value": split_value,
            "eq_html": mc.fmt_equation_html(p, q),
            "p_text": mc.fmt_poly(p),
            "q_text": mc.fmt_poly(q),
            "step_status": n["step_status"],
            "step_message": n["step_message"],
            "is_leaf": not kids and not truncated,
            "leaf_answer": loads(n["leaf_answer_json"]) if n["leaf_answer_json"] else None,
            "leaf_status": n["leaf_status"],
            "leaf_message": n["leaf_message"],
            "conds_text": [("x = " if t == "eq" else "x ≠ ") + mc.fmt_frac(v)
                           for t, v in conds],
            "domain_text": mc.describe_domain(domain),
            "truncated": truncated,
            "children": children,
        }

    def progress(nodes, ch):
        steps = [n for n in nodes.values() if kind_of(n) != "root"]
        leaves = [n for n in nodes.values() if not ch.get(n["id"])]
        steps_bad = [n for n in steps if n["step_status"] != "valid"]
        leaves_bad = [n for n in leaves if n["leaf_status"] != "correct"]
        return {
            "steps_total": len(steps),
            "steps_valid": len(steps) - len(steps_bad),
            "steps_bad": len(steps_bad),
            "leaves_total": len(leaves),
            "leaves_correct": len(leaves) - len(leaves_bad),
            "leaves_bad": len(leaves_bad),
            "can_submit": not steps_bad and not leaves_bad,
        }

    # ------------------------------------------------- 分段视图

    def build_segments(nodes, ch):
        """把演算树切成若干「线性段」，每段最多 SEGMENT_SIZE 个连续节点。

        分类分支处自然另起段：一个节点有两个分类子节点时，每支从新段开始。
        纯线性长链只在段长上限处断段，因此段数约为深度/SEGMENT_SIZE。
        全程用显式栈，不递归；按先序遍历展开，段序即阅读顺序。
        """
        root_id = next(n["id"] for n in nodes.values()
                       if n["parent_id"] is None)
        starts, segs = [], {}
        stack = [root_id]
        seen = set()
        while stack:
            start = stack.pop()
            if start in seen:
                continue
            seen.add(start)
            ids, cur, visited = [], start, set()
            while cur is not None:
                if cur in visited:          # 防御损坏数据造成的环
                    break
                visited.add(cur)
                ids.append(cur)
                kids = ch.get(cur, [])
                if len(kids) == 1 and len(ids) < SEGMENT_SIZE:
                    cur = kids[0]
                    continue
                if len(kids) == 1:          # 到了段长上限，下一段从子节点开始
                    stack.append(kids[0])
                else:                        # 叶子（无后续）或分类分支
                    stack.extend(reversed(kids))
                cur = None
            segs[start] = ids
            starts.append(start)
        node_seg = {}
        for sid, ids in segs.items():
            for nid in ids:
                node_seg[nid] = sid
        return root_id, starts, segs, node_seg

    def segment_metas(nodes, ch, starts, segs, node_seg):
        metas = []
        for index, sid in enumerate(starts):
            ids = segs[sid]
            first = nodes[sid]
            cond_text = None
            if first["cond_type"]:
                sign = "=" if first["cond_type"] == "eq" else "≠"
                cond_text = f"x {sign} {mc.fmt_frac(Fraction(first['cond_value']))}"
            first_p, _ = polys_of(first)
            step_bad = leaf_bad = leaf_total = leaves_answered = 0
            for nid in ids:
                n = nodes[nid]
                if kind_of(n) != "root" and n["step_status"] != "valid":
                    step_bad += 1
                if not ch.get(nid):
                    leaf_total += 1
                    if n["leaf_status"] != "correct":
                        leaf_bad += 1
                    if n["leaf_answer_json"]:
                        leaves_answered += 1
            last = nodes[ids[-1]]
            kids = ch.get(ids[-1], [])
            next_ids = []
            if len(kids) == 1:
                next_ids = [kids[0]]
            elif kids:
                next_ids = kids
            parent_id = first["parent_id"]
            prev_id = node_seg.get(parent_id) if parent_id is not None else None
            last_kid_ids = [node_seg[k] for k in kids if k in node_seg]
            metas.append({
                "id": sid,
                "index": index,
                "first_id": ids[0],
                "last_id": ids[-1],
                "first_parent_id": parent_id,
                "node_count": len(ids),
                "cond_text": cond_text,
                "first_p_text": mc.fmt_poly(first_p),
                "step_bad": step_bad,
                "leaf_bad": leaf_bad,
                "leaf_total": leaf_total,
                "leaves_answered": leaves_answered,
                "is_leaf_end": not kids,
                "is_split_end": len(kids) == 2,
                "next_ids": next_ids,
                "next_segment_ids": last_kid_ids,
                "prev_id": prev_id,
            })
        return metas

    def ordered_ids(starts, segs):
        out = []
        for sid in starts:
            out.extend(segs[sid])
        return out

    def segment_meta_payload(nodes, ch, q_orig):
        root_id, starts, segs, node_seg = build_segments(nodes, ch)
        metas = segment_metas(nodes, ch, starts, segs, node_seg)
        return root_id, starts, segs, node_seg, metas

    def node_brief(nodes, ch, q_orig, nid, conds=None):
        n = nodes[nid]
        p, q = polys_of(n)
        if conds is None:
            conds = path_conds(nodes, nid)
        domain = mc.comparison_domain(q_orig, conds)
        kids = ch.get(nid, [])
        cond_text = None
        if n["cond_type"]:
            sign = "=" if n["cond_type"] == "eq" else "≠"
            cond_text = f"x {sign} {mc.fmt_frac(Fraction(n['cond_value']))}"
        split_value = None
        if len(kids) == 2 and nodes[kids[0]]["cond_value"] is not None:
            split_value = mc.fmt_frac(Fraction(nodes[kids[0]]["cond_value"]))
        prev_eq_html = None
        if n["parent_id"] is not None and n["parent_id"] in nodes:
            pp, pq = polys_of(nodes[n["parent_id"]])
            prev_eq_html = mc.fmt_equation_html(pp, pq)
        return {
            "id": nid,
            "parent_id": n["parent_id"],
            "kind": kind_of(n),
            "cond_text": cond_text,
            "split_value": split_value,
            "eq_html": mc.fmt_equation_html(p, q),
            "p_text": mc.fmt_poly(p),
            "q_text": mc.fmt_poly(q),
            "prev_eq_html": prev_eq_html,
            "step_status": n["step_status"],
            "step_message": n["step_message"],
            "is_leaf": not kids,
            "child_count": len(kids),
            "leaf_answer": loads(n["leaf_answer_json"]) if n["leaf_answer_json"] else None,
            "leaf_status": n["leaf_status"],
            "leaf_message": n["leaf_message"],
            "conds_text": [("x = " if t == "eq" else "x ≠ ") + mc.fmt_frac(v)
                           for t, v in conds],
            "domain_text": mc.describe_domain(domain),
        }

    def segment_payload(aid, sid):
        attempt, problem, nodes = load_attempt(aid)
        ch = children_map(nodes)
        q_orig = mc.poly_from_json(loads(problem["q_json"]))
        p_orig = mc.poly_from_json(loads(problem["p_json"]))
        root_id, starts, segs, node_seg, metas = segment_meta_payload(
            nodes, ch, q_orig)
        if sid not in segs:
            abort(404)
        ids = segs[sid]
        # 段的起点是一个节点 id；每段都从该起点的当前分支条件重新累计，
        # 所以从任意段进入都能显示完整「沿途分支条件」。
        conds = path_conds(nodes, ids[0])
        lines = []
        for i, nid in enumerate(ids):
            n = nodes[nid]
            if i > 0 and n["cond_type"]:
                conds.append((n["cond_type"], Fraction(n["cond_value"])))
            lines.append(node_brief(nodes, ch, q_orig, nid, conds))
        meta = next(m for m in metas if m["id"] == sid)
        index_of = {sid0: i for i, sid0 in enumerate(starts)}
        next_segments = [
            {"id": nid,
             "cond_text": metas[index_of[nid]]["cond_text"] if nid in index_of else None}
            for nid in meta["next_segment_ids"]
        ]
        # 完整分支路径（从原题起）：分段只是显示单位，分支条件仍完整累计
        path = []
        for pid in path_ids(nodes, ids[0]):
            n = nodes[pid]
            if n["cond_type"]:
                path.append({
                    "node_id": pid,
                    "cond_text": ("x = " if n["cond_type"] == "eq" else "x ≠ ")
                                 + mc.fmt_frac(Fraction(n["cond_value"])),
                })
        return {
            "attempt": attempt,
            "problem": {
                "id": problem["id"],
                "title": problem["title"],
                "eq_html": mc.fmt_equation_html(p_orig, q_orig),
                "domain_text": mc.describe_domain(mc.comparison_domain(q_orig, [])),
            },
            "segment": {
                "id": sid,
                "index": meta["index"],
                "total": len(starts),
                "first_id": meta["first_id"],
                "last_id": meta["last_id"],
                "node_count": meta["node_count"],
                "cond_text": meta["cond_text"],
                "next_segments": next_segments,
                "path": path,
                "nodes": lines,
            },
            "progress": progress(nodes, ch),
        }

    def overview_payload(aid):
        attempt, problem, nodes = load_attempt(aid)
        ch = children_map(nodes)
        q_orig = mc.poly_from_json(loads(problem["q_json"]))
        p_orig = mc.poly_from_json(loads(problem["p_json"]))
        root_id, starts, segs, node_seg, metas = segment_meta_payload(
            nodes, ch, q_orig)
        ordered = ordered_ids(starts, segs)
        first_bad_step = None
        first_unanswered = None
        first_bad_leaf = None
        for nid in ordered:
            n = nodes[nid]
            if (first_bad_step is None and kind_of(n) != "root"
                    and n["step_status"] != "valid"):
                first_bad_step = nid
            if not ch.get(nid):
                if first_unanswered is None and not n["leaf_answer_json"]:
                    first_unanswered = nid
                if first_bad_leaf is None and n["leaf_status"] != "correct":
                    first_bad_leaf = nid
        def target(nid, text):
            if nid is None:
                return None
            return {"node_id": nid, "segment_id": node_seg.get(nid),
                    "text": text}
        return {
            "attempt": attempt,
            "problem": {
                "id": problem["id"],
                "title": problem["title"],
                "eq_html": mc.fmt_equation_html(p_orig, q_orig),
                "domain_text": mc.describe_domain(mc.comparison_domain(q_orig, [])),
            },
            "progress": progress(nodes, ch),
            "segment_size": SEGMENT_SIZE,
            "segments": metas,
            "first_segment_id": starts[0] if starts else None,
            "last_segment_id": starts[-1] if starts else None,
            "jump": {
                "first_bad_step": target(first_bad_step, "未通过的步骤"),
                "first_unanswered_leaf": target(first_unanswered, "未答末支"),
                "first_bad_leaf": target(first_bad_leaf, "未通过的末支答案"),
            },
        }

    def tree_payload(aid):
        """兼容旧接口的一次性树视图。深树超过 LEGACY_TREE_MAX_DEPTH 会截断，
        新前端请用 /overview + /segments/<id>。"""
        attempt, problem, nodes = load_attempt(aid)
        ch = children_map(nodes)
        root_id = next(n["id"] for n in nodes.values() if n["parent_id"] is None)
        q_orig = mc.poly_from_json(loads(problem["q_json"]))
        p_orig = mc.poly_from_json(loads(problem["p_json"]))
        return {
            "attempt": attempt,
            "problem": {
                "id": problem["id"],
                "title": problem["title"],
                "eq_html": mc.fmt_equation_html(p_orig, q_orig),
                "domain_text": mc.describe_domain(mc.comparison_domain(q_orig, [])),
            },
            "root": node_view(nodes, ch, q_orig, root_id),
            "progress": progress(nodes, ch),
        }

    # ------------------------------------------------------------ 页面

    @app.route("/")
    def index():
        return render_template("index.html",
                               problems=db.list_problems(),
                               attempts=db.list_attempts())

    @app.route("/teacher")
    def teacher():
        return render_template("teacher.html",
                               problems=db.list_problems(),
                               attempts=db.list_attempts())

    @app.route("/attempt/<int:aid>")
    def work(aid):
        attempt = db.get_attempt(aid)
        if not attempt:
            abort(404)
        readonly = bool(attempt["submitted"]) or request.args.get("readonly") == "1"
        return render_template("work.html", aid=aid, readonly=readonly)

    # ------------------------------------------------------------ API：题目与作答

    @app.post("/api/problems")
    @api
    def api_create_problem():
        data = request.get_json(force=True)
        title = (data.get("title") or "").strip() or "未命名题目"
        p = mc.parse_poly(data.get("p", ""))
        q = mc.parse_poly(data.get("q", ""))
        if mc.is_zero(q):
            raise mc.ParseError("分母 Q 不能恒为零")
        pid = db.create_problem(title, dumps_poly(mc.poly_to_json(p)),
                                dumps_poly(mc.poly_to_json(q)))
        return jsonify({"ok": True, "id": pid})

    @app.post("/api/attempts")
    @api
    def api_create_attempt():
        data = request.get_json(force=True)
        problem = db.get_problem(int(data.get("problem_id", 0)))
        if not problem:
            raise ValueError("题目不存在")
        student = (data.get("student") or "").strip() or "匿名"
        aid = db.create_attempt(problem["id"], student)
        db.add_node(aid, None, problem["p_json"], problem["q_json"],
                    step_status="valid", step_message="原题")
        return jsonify({"ok": True, "id": aid})

    @app.get("/api/attempts/<int:aid>/tree")
    @api
    def api_tree(aid):
        return jsonify(tree_payload(aid))

    @app.get("/api/attempts/<int:aid>/overview")
    @api
    def api_overview(aid):
        """全卷进度与分段目录（不含全部节点内容，长卷也只返回摘要）。"""
        return jsonify(overview_payload(aid))

    @app.get("/api/attempts/<int:aid>/segments/<int:sid>")
    @api
    def api_segment(aid, sid):
        """按段取数：只返回该段连续节点的详情，不随总长度线性变深。"""
        return jsonify(segment_payload(aid, sid))

    # ------------------------------------------------------------ API：演算操作

    @app.post("/api/nodes/<int:nid>/rewrite")
    @api
    def api_rewrite(nid):
        data = request.get_json(force=True)
        aid = int(data["attempt_id"])
        attempt, problem, nodes = load_attempt(aid)
        require_editable(attempt)
        node = get_node(nodes, nid)
        ch = children_map(nodes)
        if ch.get(nid):
            raise ValueError("该步骤已有后续，请先删除后续或在其分支上继续")
        p = mc.parse_poly(data.get("p", ""))
        q = mc.parse_poly(data.get("q", ""))
        if mc.is_zero(q):
            raise mc.ParseError("分母 Q 不能恒为零")
        q_orig = mc.poly_from_json(loads(problem["q_json"]))
        conds = path_conds(nodes, nid)
        ok, msg = mc.check_step(q_orig, conds, *polys_of(node), p, q)
        db.add_node(aid, nid, dumps_poly(mc.poly_to_json(p)),
                    dumps_poly(mc.poly_to_json(q)),
                    step_status="valid" if ok else "invalid", step_message=msg)
        return jsonify({"ok": True, "valid": ok, "message": msg})

    @app.post("/api/nodes/<int:nid>/split")
    @api
    def api_split(nid):
        data = request.get_json(force=True)
        aid = int(data["attempt_id"])
        attempt, problem, nodes = load_attempt(aid)
        require_editable(attempt)
        node = get_node(nodes, nid)
        ch = children_map(nodes)
        if ch.get(nid):
            raise ValueError("该步骤已有后续，请先删除后续")
        a = mc.parse_rational(data.get("value", ""))
        q_orig = mc.poly_from_json(loads(problem["q_json"]))
        conds = path_conds(nodes, nid)
        d_eq = mc.comparison_domain(q_orig, conds + [("eq", a)])
        a_txt = mc.fmt_frac(a)
        msg_eq = f"分类讨论：x = {a_txt}"
        if d_eq.is_empty():
            msg_eq += "；注意：该值不在原题定义域内或与本支已有条件矛盾，本支定义域为空"
        msg_neq = f"分类讨论：x ≠ {a_txt}"
        db.add_node(aid, nid, node["p_json"], node["q_json"],
                    cond_type="eq", cond_value=str(a),
                    step_status="valid", step_message=msg_eq)
        db.add_node(aid, nid, node["p_json"], node["q_json"],
                    cond_type="neq", cond_value=str(a),
                    step_status="valid", step_message=msg_neq)
        return jsonify({"ok": True})

    @app.post("/api/nodes/<int:nid>/edit")
    @api
    def api_edit(nid):
        """修改某一步的等式：本步立即重判，受影响的下游旧判定失效。"""
        data = request.get_json(force=True)
        aid = int(data["attempt_id"])
        attempt, problem, nodes = load_attempt(aid)
        require_editable(attempt)
        node = get_node(nodes, nid)
        if kind_of(node) != "rewrite":
            raise ValueError("只能修改改写步骤的等式（分类分支的等式随其父步骤）")
        p = mc.parse_poly(data.get("p", ""))
        q = mc.parse_poly(data.get("q", ""))
        if mc.is_zero(q):
            raise mc.ParseError("分母 Q 不能恒为零")
        q_orig = mc.poly_from_json(loads(problem["q_json"]))
        parent = nodes[node["parent_id"]]
        conds = path_conds(nodes, nid)
        ok, msg = mc.check_step(q_orig, conds, *polys_of(parent), p, q)
        db.update_node(nid,
                       p_json=dumps_poly(mc.poly_to_json(p)),
                       q_json=dumps_poly(mc.poly_to_json(q)),
                       step_status="valid" if ok else "invalid",
                       step_message=msg)
        node["p_json"] = dumps_poly(mc.poly_to_json(p))
        node["q_json"] = dumps_poly(mc.poly_to_json(q))
        node["step_status"] = "valid" if ok else "invalid"
        node["step_message"] = msg
        ch = children_map(nodes)
        if not ch.get(nid) and node["leaf_status"]:
            db.update_node(nid, leaf_status="stale")
            node["leaf_status"] = "stale"
        after_equation_change(nodes, ch, nid)
        return jsonify({"ok": True, "valid": ok, "message": msg})

    @app.post("/api/nodes/<int:nid>/edit_split")
    @api
    def api_edit_split(nid):
        """修改分类讨论的分界值：两个分支子树内的旧判定全部失效。"""
        data = request.get_json(force=True)
        aid = int(data["attempt_id"])
        attempt, problem, nodes = load_attempt(aid)
        require_editable(attempt)
        node = get_node(nodes, nid)
        ch = children_map(nodes)
        kids = ch.get(nid, [])
        if len(kids) != 2 or not all(nodes[k]["cond_type"] for k in kids):
            raise ValueError("该步骤没有分类讨论分支")
        a = mc.parse_rational(data.get("value", ""))
        q_orig = mc.poly_from_json(loads(problem["q_json"]))
        conds = path_conds(nodes, nid)
        d_eq = mc.comparison_domain(q_orig, conds + [("eq", a)])
        a_txt = mc.fmt_frac(a)
        msg_eq = f"分类讨论：x = {a_txt}"
        if d_eq.is_empty():
            msg_eq += "；注意：该值不在原题定义域内或与本支已有条件矛盾，本支定义域为空"
        msg_neq = f"分类讨论：x ≠ {a_txt}"
        for k in kids:
            db.update_node(k, cond_value=str(a),
                           step_message=msg_eq if nodes[k]["cond_type"] == "eq"
                           else msg_neq)
            nodes[k]["cond_value"] = str(a)
            nodes[k]["step_message"] = (
                msg_eq if nodes[k]["cond_type"] == "eq" else msg_neq)
            stale_whole_subtree(nodes, ch, k)
        return jsonify({"ok": True})

    @app.post("/api/nodes/<int:nid>/delete")
    @api
    def api_delete(nid):
        data = request.get_json(force=True)
        aid = int(data["attempt_id"])
        attempt, problem, nodes = load_attempt(aid)
        require_editable(attempt)
        node = get_node(nodes, nid)
        if kind_of(node) != "rewrite":
            raise ValueError("只能删除改写步骤（分类分支请用「撤销分类讨论」）")
        ch = children_map(nodes)
        db.delete_nodes(subtree_ids(ch, nid))
        return jsonify({"ok": True})

    @app.post("/api/nodes/<int:nid>/delete_children")
    @api
    def api_delete_children(nid):
        data = request.get_json(force=True)
        aid = int(data["attempt_id"])
        attempt, problem, nodes = load_attempt(aid)
        require_editable(attempt)
        get_node(nodes, nid)
        ch = children_map(nodes)
        ids = []
        for kid in ch.get(nid, []):
            ids.extend(subtree_ids(ch, kid))
        db.delete_nodes(ids)
        return jsonify({"ok": True})

    @app.post("/api/nodes/<int:nid>/revalidate")
    @api
    def api_revalidate(nid):
        data = request.get_json(force=True)
        aid = int(data["attempt_id"])
        attempt, problem, nodes = load_attempt(aid)
        require_editable(attempt)
        get_node(nodes, nid)
        ch = children_map(nodes)
        q_orig = mc.poly_from_json(loads(problem["q_json"]))
        msg = revalidate_node(nodes, ch, q_orig, nid)
        return jsonify({"ok": True, "message": msg})

    @app.post("/api/attempts/<int:aid>/revalidate_all")
    @api
    def api_revalidate_all(aid):
        attempt, problem, nodes = load_attempt(aid)
        require_editable(attempt)
        ch = children_map(nodes)
        q_orig = mc.poly_from_json(loads(problem["q_json"]))
        done, failed = 0, 0
        for nid in sorted(nodes):
            n = nodes[nid]
            need_step = kind_of(n) == "rewrite" and n["step_status"] == "stale"
            need_leaf = not ch.get(nid) and n["leaf_status"] == "stale"
            if not (need_step or need_leaf):
                continue
            try:
                revalidate_node(nodes, ch, q_orig, nid)
                done += 1
            except ValueError:
                failed += 1
        return jsonify({"ok": True, "revalidated": done, "skipped": failed})

    @app.post("/api/nodes/<int:nid>/answer")
    @api
    def api_answer(nid):
        data = request.get_json(force=True)
        aid = int(data["attempt_id"])
        attempt, problem, nodes = load_attempt(aid)
        require_editable(attempt)
        node = get_node(nodes, nid)
        ch = children_map(nodes)
        if ch.get(nid):
            raise ValueError("该步骤不是末支")
        if node["step_status"] != "valid":
            raise ValueError("请先使本步变形判定通过，再填写末支解集")
        ans_type = data.get("type")
        if ans_type not in ("empty", "finite", "identity", "cofinite"):
            raise ValueError("未知的答案类型")
        values = mc.parse_value_list(data.get("values", "")) \
            if ans_type in ("finite", "cofinite") else []
        q_orig = mc.poly_from_json(loads(problem["q_json"]))
        conds = path_conds(nodes, nid)
        ok, msg = mc.check_leaf_answer(q_orig, conds, *polys_of(node),
                                       ans_type, values)
        ans_json = json.dumps({"type": ans_type,
                               "values": [str(v) for v in values]},
                              ensure_ascii=False)
        db.update_node(nid, leaf_answer_json=ans_json,
                       leaf_status="correct" if ok else "incorrect",
                       leaf_message=msg)
        return jsonify({"ok": True, "correct": ok, "message": msg})

    @app.post("/api/attempts/<int:aid>/submit")
    @api
    def api_submit(aid):
        attempt, problem, nodes = load_attempt(aid)
        require_editable(attempt)
        ch = children_map(nodes)
        prog = progress(nodes, ch)
        if not prog["can_submit"]:
            raise ValueError(
                f"还不能交卷：{prog['steps_bad']} 个变形步骤未通过或失效，"
                f"{prog['leaves_bad']} 个末支答案未通过")
        q_orig = mc.poly_from_json(loads(problem["q_json"]))
        p_orig = mc.poly_from_json(loads(problem["p_json"]))
        total = mc.SSet.finite()
        for n in nodes.values():
            if ch.get(n["id"]):
                continue
            conds = path_conds(nodes, n["id"])
            domain = mc.comparison_domain(q_orig, conds)
            total = total.union(mc.equation_solutions(*polys_of(n), domain))
        d0 = mc.comparison_domain(q_orig, [])
        direct = mc.equation_solutions(p_orig, q_orig, d0)
        final_text = mc.describe_sset(total, d0)
        consistent = total.equal(direct)
        db.mark_submitted(aid, final_text)
        return jsonify({"ok": True, "final_text": final_text,
                        "consistent": consistent})

    return app


def seed_demo(db):
    """首次启动时放入示例题目。"""
    if db.list_problems():
        return
    demos = [
        ("示例 1：约分与增根", "(x-1)(x-2)", "(x-2)(x+3)"),
        ("示例 2：需要分类讨论", "2(x-1)(x+2)", "(x-1)(x-4)"),
    ]
    for title, p, q in demos:
        pid = db.create_problem(title, dumps_poly(mc.poly_to_json(mc.parse_poly(p))),
                                dumps_poly(mc.poly_to_json(mc.parse_poly(q))))
        _ = pid

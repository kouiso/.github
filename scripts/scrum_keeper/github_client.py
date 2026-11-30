"""gh api graphql の薄い包み。読みと書きを 1 つの面にまとめ、試験では FakeClient に差し替える。

項目の名前で引く。id は固定で持たん。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from .model import ESTIMATE_FIELDS, ITERATION_DAYS, Board, Item, Iteration, parse_ts


class GhError(Exception):
    pass


class GhRateLimit(GhError):
    """上限の返事（一次・二次どちらも）。再試行と HALT の数え方が他の失敗と違うので別の型にする。"""


RATE_LIMIT_RE = re.compile(r"rate limit|secondary rate|\b429\b|abuse|RATE_LIMITED", re.I)


def gh_path() -> str:
    env = os.environ.get("SCRUM_KEEPER_GH")
    if env:
        return env
    return "/opt/homebrew/bin/gh" if Path("/opt/homebrew/bin/gh").exists() else (shutil.which("gh") or "gh")


def gh_auth_ok() -> bool:
    p = subprocess.run([gh_path(), "auth", "status"], capture_output=True, text=True)
    return p.returncode == 0


def _lit(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


# ------------------------------------------------------------------ 読み取りの形
BOARD_Q = """query($login:String!,$n:Int!,$after:String){repositoryOwner(login:$login){... on ProjectV2Owner{projectV2(number:$n){
 id title shortDescription
 fields(first:50){nodes{
  ... on ProjectV2FieldCommon{id name dataType}
  ... on ProjectV2SingleSelectField{options{id name}}
  ... on ProjectV2IterationField{configuration{duration
    iterations{id title startDate duration} completedIterations{id title startDate duration}}}}}
 items(first:100,after:$after,orderBy:{field:POSITION,direction:ASC}){pageInfo{hasNextPage endCursor} nodes{id type
  content{__typename
   ... on Issue{id number state updatedAt closedAt repository{nameWithOwner} labels(first:50){pageInfo{hasNextPage endCursor} nodes{name}}
     parent{number repository{nameWithOwner}} subIssues(first:50){nodes{number repository{nameWithOwner}}}}
   ... on PullRequest{number}}
  fieldValues(first:25){nodes{
   ... on ProjectV2ItemFieldSingleSelectValue{name field{... on ProjectV2FieldCommon{name}}}
   ... on ProjectV2ItemFieldIterationValue{iterationId field{... on ProjectV2FieldCommon{name}}}
   ... on ProjectV2ItemFieldNumberValue{number field{... on ProjectV2FieldCommon{name}}}}}}}}}}}"""

ITEM_FIELDS_Q = """query($id:ID!){node(id:$id){... on ProjectV2Item{fieldValues(first:25){nodes{
  ... on ProjectV2ItemFieldIterationValue{iterationId field{... on ProjectV2FieldCommon{name}}}}}}}}"""

STATUS_UPDATES_Q = """query($id:ID!){node(id:$id){... on ProjectV2{statusUpdates(first:30,orderBy:{field:CREATED_AT,direction:DESC}){nodes{body}}}}}"""

REPOS_Q = """query($login:String!,$after:String){repositoryOwner(login:$login){repositories(first:100,after:$after,isArchived:false){
 pageInfo{hasNextPage endCursor} nodes{nameWithOwner object(expression:"HEAD:.github/scrum-board.yml"){... on Blob{text}}}}}}"""

LABELS_Q = """query($id:ID!,$after:String){node(id:$id){... on Issue{labels(first:100,after:$after){
 pageInfo{hasNextPage endCursor} nodes{name}}}}}"""

ISSUES_Q = """query($o:String!,$r:String!,$after:String){repository(owner:$o,name:$r){issues(states:OPEN,first:100,after:$after){
 pageInfo{hasNextPage endCursor} nodes{id number}}}}"""


def _key(repo: dict | None, number: int) -> str | None:
    """repository が null（消えた・見えん repo）の時は None。"""
    if not repo or not repo.get("nameWithOwner"):
        return None
    return f'{repo["nameWithOwner"]}#{number}'


# 書く直前の読み直しで、その課題が盤から消えとった時の印。どの Iteration の id とも一致せんので race として飛ばす
ITEM_GONE = "\0gone"


def parse_board(node: dict, owner: str, number: int, item_nodes: list[dict]) -> Board:
    """projectV2 のノード（項目の頁は item_nodes に足した物）から Board を作る。"""
    board = Board(owner=owner, number=number, project_id=node["id"], title=node.get("title") or "",
                  description=node.get("shortDescription") or "")
    for f in node["fields"]["nodes"]:
        if not f or "name" not in f:
            continue
        board.field_ids[f["name"]] = f["id"]
        if "options" in f:
            board.status_options[f["name"]] = {o["name"]: o["id"] for o in f["options"]}
        if "configuration" in f and f["configuration"]:
            cfg = f["configuration"]
            board.iteration_duration = cfg.get("duration") or 7
            seen = set()
            for it in (cfg.get("completedIterations") or []) + (cfg.get("iterations") or []):
                if it["id"] in seen:
                    continue
                seen.add(it["id"])
                board.iterations.append(Iteration(it["id"], it["title"], dt.date.fromisoformat(it["startDate"]),
                                                  it.get("duration") or 7))
    board.iterations.sort(key=lambda i: i.start)
    if board.iterations:
        board.iteration_start = board.iterations[0].start  # 設定の startDate は読めんので最初の週で代用
    # item_nodes は API が返した順（頁をつないだ順）。その何番目かを盤の並び順として持つ
    for pos, nd in enumerate(item_nodes):
        if not nd:
            continue  # 読んどる間に消えた課題は null で返る
        c = nd.get("content") or {}
        kind = c.get("__typename") or "DraftIssue"
        it = Item(item_id=nd["id"], kind=kind, position=pos)
        if kind == "Issue":
            repo = c.get("repository") or {}
            if not repo.get("nameWithOwner"):
                continue  # 消えた・見えん repo の課題は読めんので数にも入れん（1 枚のために盤全部を落とさん）
            it.repo = repo["nameWithOwner"]
            it.number = c["number"]
            it.node_id = c.get("id") or ""
            it.state = c.get("state") or ""
            it.updated_at = parse_ts(c.get("updatedAt"))
            it.closed_at = parse_ts(c.get("closedAt"))
            if c.get("parent"):
                it.parent = _key(c["parent"].get("repository"), c["parent"].get("number"))
            kids = [_key((s or {}).get("repository"), (s or {}).get("number"))
                    for s in ((c.get("subIssues") or {}).get("nodes") or [])]
            it.children = [k for k in kids if k]
            it.labels = tuple(n["name"] for n in ((c.get("labels") or {}).get("nodes") or []) if n and n.get("name"))
        elif kind == "PullRequest":
            it.number = c.get("number") or 0
        numbers: dict[str, float] = {}
        # 読むのは Iteration・Status・Priority・Story Point（旧 Estimate）だけ。それ以外の項目は在っても無くても見ん
        for fv in (nd.get("fieldValues") or {}).get("nodes") or []:
            fname = ((fv or {}).get("field") or {}).get("name")
            if not fname:
                continue
            if "iterationId" in fv:
                it.iteration_id = fv["iterationId"]
            elif "name" in fv:
                if fname == "Status":
                    it.status = fv["name"]
                elif fname == "Priority":
                    it.priority = fv["name"]
            elif "number" in fv and fname in ESTIMATE_FIELDS:
                numbers[fname] = fv["number"]
        it.estimate = next((numbers[f] for f in ESTIMATE_FIELDS if f in numbers), None)
        board.items.append(it)
    return board


def parse_yml_target(text: str) -> tuple[str, int] | None:
    """.github/scrum-board.yml の owner と project_number だけを読む（PyYAML に頼らん）。"""
    o = re.search(r"^owner:\s*['\"]?([\w.-]+)['\"]?\s*$", text or "", re.M)
    n = re.search(r"^project_number:\s*['\"]?(\d+)['\"]?\s*$", text or "", re.M)
    if not (o and n):
        return None
    return o.group(1), int(n.group(1))


class GhClient:
    """本物。gh の認証をそのまま使う。"""

    def __init__(self):
        self.calls = 0

    def _gql(self, query: str, **variables) -> dict:
        args = [gh_path(), "api", "graphql", "-f", "query=" + query]
        for k, v in variables.items():
            if v is None:
                continue
            args += ["-F" if isinstance(v, (int, bool)) else "-f", f"{k}={v}"]
        self.calls += 1
        p = subprocess.run(args, capture_output=True, text=True)
        try:
            d = json.loads(p.stdout)
        except ValueError:
            d = None
        errors = (d or {}).get("errors") if isinstance(d, dict) else None
        if p.returncode != 0 or errors:
            # 中身（題名など）に "rate limit" と書いてあっても誤判定せんよう、失敗の時の返事だけを見る
            blob = p.stderr + " " + " ".join(f"{e.get('type', '')} {e.get('message', '')}" for e in (errors or [])
                                              if isinstance(e, dict))
            if p.returncode != 0 and d is None:
                blob += " " + p.stdout
            elif isinstance(d, dict) and not errors:
                blob += " " + str(d.get("message", ""))
            if RATE_LIMIT_RE.search(blob):
                raise GhRateLimit("rate limited")
        if d is None:
            raise GhError(f"gh exit {p.returncode}: unparseable output")
        if errors and not d.get("data"):
            raise GhError("graphql error: " + str(errors[0].get("type") or errors[0].get("message", ""))[:120])
        if p.returncode != 0:
            raise GhError(f"gh exit {p.returncode}")
        return d

    # ---- 読み ----
    def read_board(self, owner: str, number: int) -> Board:
        item_nodes: list[dict] = []
        after = None
        node = None
        while True:
            d = self._gql(BOARD_Q, login=owner, n=number, after=after)
            owner_node = d["data"]["repositoryOwner"]
            if not owner_node or not owner_node.get("projectV2"):
                raise GhError(f"board {owner}/{number} not found")
            proj = owner_node["projectV2"]
            node = node or proj
            page = proj["items"]
            item_nodes += page["nodes"]
            if not page["pageInfo"]["hasNextPage"]:
                break
            after = page["pageInfo"]["endCursor"]
        for nd in item_nodes:
            self._complete_labels(nd)
        return parse_board(node, owner, number, item_nodes)

    def _complete_labels(self, nd: dict | None) -> None:
        """課題のラベルが 50 件を超える時、残りの頁を読んで nodes に足す。

        no-iteration が 50 件目より後ろに有ると、頁を読まん限り除外の判定から漏れて週に入れてしまうため。
        """
        c = (nd or {}).get("content") or {}
        labels = c.get("labels") or {}
        info = labels.get("pageInfo") or {}
        while info.get("hasNextPage") and c.get("id"):
            d = self._gql(LABELS_Q, id=c["id"], after=info.get("endCursor"))
            page = (((d.get("data") or {}).get("node") or {}).get("labels"))
            if not page:
                break
            labels["nodes"] = (labels.get("nodes") or []) + (page.get("nodes") or [])
            info = page.get("pageInfo") or {}
            labels["pageInfo"] = info

    def read_board_head(self, owner: str, number: int) -> tuple[str, str]:
        d = self._gql("query($login:String!,$n:Int!){repositoryOwner(login:$login){... on ProjectV2Owner{"
                      "projectV2(number:$n){title shortDescription}}}}", login=owner, n=number)
        node = (d["data"]["repositoryOwner"] or {}).get("projectV2")
        if not node:
            raise GhError(f"board {owner}/{number} not found")
        return node["title"] or "", node["shortDescription"] or ""

    def read_item_fields(self, board: Board, item: Item) -> str | None:
        """書く直前に読み直す今の Iteration の id。"""
        d = self._gql(ITEM_FIELDS_Q, id=item.item_id)
        node = (d.get("data") or {}).get("node")
        if not node:
            return ITEM_GONE
        for fv in (node.get("fieldValues") or {}).get("nodes") or []:
            fname = ((fv or {}).get("field") or {}).get("name")
            if fname == "Iteration" and "iterationId" in fv:
                return fv["iterationId"]
        return None

    def list_status_updates(self, board: Board) -> list[str]:
        d = self._gql(STATUS_UPDATES_Q, id=board.project_id)
        node = (d.get("data") or {}).get("node")
        if not node:
            raise GhError(f"board {board.ref} not found")
        return [(n or {}).get("body") or "" for n in (node.get("statusUpdates") or {}).get("nodes") or []]

    def list_mapped_repos(self, board: Board) -> list[str]:
        out, after = [], None
        while True:
            d = self._gql(REPOS_Q, login=board.owner, after=after)
            page = ((d.get("data") or {}).get("repositoryOwner") or {}).get("repositories")
            if not page:
                raise GhError(f"owner {board.owner} not found")
            for r in page.get("nodes") or []:
                if not r:
                    continue
                text = (r.get("object") or {}).get("text") or ""
                tgt = parse_yml_target(text)
                if tgt and tgt[0].lower() == board.owner.lower() and tgt[1] == board.number:
                    out.append(r["nameWithOwner"])
            if not page["pageInfo"]["hasNextPage"]:
                return out
            after = page["pageInfo"]["endCursor"]

    def list_open_issues(self, repo: str) -> list[tuple[int, str]]:
        o, r = repo.split("/")
        out, after = [], None
        while True:
            d = self._gql(ISSUES_Q, o=o, r=r, after=after)
            page = ((d.get("data") or {}).get("repository") or {}).get("issues")
            if not page:
                raise GhError(f"repo {repo} not found")
            out += [(n["number"], n["id"]) for n in page.get("nodes") or [] if n]
            if not page["pageInfo"]["hasNextPage"]:
                return out
            after = page["pageInfo"]["endCursor"]

    # ---- 書き ----
    def set_item_fields(self, board: Board, item: Item, iteration_id: str) -> None:
        """書くのは Iteration だけ。"""
        self._gql("mutation{" + self._set_value("a", board, item, "Iteration",
                                                f"{{iterationId:{_lit(iteration_id)}}}") + "}")

    @staticmethod
    def _set_value(alias: str, board: Board, item: Item, fname: str, value: str) -> str:
        fid = board.field_ids.get(fname)
        if not fid:
            raise GhError(f"field {fname} missing on {board.ref}")
        return (f'{alias}:updateProjectV2ItemFieldValue(input:{{projectId:{_lit(board.project_id)},'
                f'itemId:{_lit(item.item_id)},fieldId:{_lit(fid)},value:{value}}}){{projectV2Item{{id}}}}')

    def update_iteration_config(self, board: Board, iterations: list[Iteration]) -> None:
        fid = board.field_ids.get("Iteration")
        if not fid or not board.iteration_start:
            raise GhError("iteration field missing")
        rows = []
        for it in sorted(iterations, key=lambda i: i.start):
            idpart = f"id:{_lit(it.id)}," if it.id and not it.id.startswith("new:") else ""
            rows.append(f"{{{idpart}title:{_lit(it.title)},startDate:{_lit(it.start.isoformat())},duration:{it.duration}}}")
        self._gql(f'mutation{{updateProjectV2Field(input:{{fieldId:{_lit(fid)},iterationConfiguration:{{'
                  f'startDate:{_lit(board.iteration_start.isoformat())},duration:{ITERATION_DAYS},'
                  f'iterations:[{",".join(rows)}]}}}}){{projectV2Field{{... on ProjectV2IterationField{{id}}}}}}}}')

    def add_item_backlog(self, board: Board, content_node_id: str) -> str:
        d = self._gql(f'mutation{{addProjectV2ItemById(input:{{projectId:{_lit(board.project_id)},'
                      f'contentId:{_lit(content_node_id)}}}){{item{{id}}}}}}')
        item_id = d["data"]["addProjectV2ItemById"]["item"]["id"]
        opt = (board.status_options.get("Status") or {}).get("Backlog")
        sid = board.field_ids.get("Status")
        if opt and sid:
            self._gql(f'mutation{{updateProjectV2ItemFieldValue(input:{{projectId:{_lit(board.project_id)},'
                      f'itemId:{_lit(item_id)},fieldId:{_lit(sid)},value:{{singleSelectOptionId:{_lit(opt)}}}}}){{projectV2Item{{id}}}}}}')
        return item_id

    def set_description(self, board: Board, text: str) -> None:
        self._gql(f'mutation{{updateProjectV2(input:{{projectId:{_lit(board.project_id)},'
                  f'shortDescription:{_lit(text)}}}){{projectV2{{id}}}}}}')

    def create_status_update(self, board: Board, body: str, start: dt.date, target: dt.date, status: str) -> None:
        self._gql(f'mutation{{createProjectV2StatusUpdate(input:{{projectId:{_lit(board.project_id)},'
                  f'body:{_lit(body)},startDate:{_lit(start.isoformat())},targetDate:{_lit(target.isoformat())},'
                  f'status:{status}}}){{statusUpdate{{id}}}}}}')


class FakeClient:
    """試験と --fixture 用。Board を丸ごとメモリに持ち、書き込みは Board を直接書き換えて記録する。"""

    def __init__(self, boards: dict[str, Board], repos: dict[str, dict] | None = None):
        self.boards = boards  # "owner/n" -> Board
        self.repos = repos or {}  # repo -> {"yml": str, "issues": [(n, node_id, kind)]}
        self.status_updates: dict[str, list[str]] = {}
        self.writes: list[tuple] = []
        self.reads = 0
        self.before_read_item = None  # 競合の再現用フック: f(board, item)
        self.fail_writes = False
        self.rate_limit_writes = 0  # 次の N 回の書き込みを上限の返事にする
        self.auth_ok = True

    @classmethod
    def from_fixture_dir(cls, directory: Path) -> "FakeClient":
        boards, repos = {}, {}
        for p in sorted(Path(directory).glob("*.json")):
            d = json.loads(p.read_text())
            if "project" in d:
                owner, num = d["owner"], d["number"]
                boards[f"{owner}/{num}"] = parse_board(d["project"], owner, num, d["project"]["items"]["nodes"])
            if "repos" in d:
                repos.update(d["repos"])
        return cls(boards, repos)

    def read_board(self, owner: str, number: int) -> Board:
        self.reads += 1
        b = self.boards.get(f"{owner}/{number}")
        if b is None:
            raise GhError(f"board {owner}/{number} not found")
        return b.copy()

    def read_board_head(self, owner: str, number: int) -> tuple[str, str]:
        b = self.boards.get(f"{owner}/{number}")
        if b is None:
            raise GhError(f"board {owner}/{number} not found")
        return b.title, b.description

    def _live(self, board: Board) -> Board:
        return self.boards[board.ref]

    def _live_item(self, board: Board, item: Item) -> Item:
        for it in self._live(board).items:
            if it.item_id == item.item_id:
                return it
        raise GhError("item not found")

    def read_item_fields(self, board: Board, item: Item):
        live = self._live_item(board, item)
        if self.before_read_item:
            self.before_read_item(self._live(board), live)
        return live.iteration_id

    def list_status_updates(self, board: Board) -> list[str]:
        return list(self.status_updates.get(board.ref, []))

    def list_mapped_repos(self, board: Board) -> list[str]:
        out = []
        for repo, info in self.repos.items():
            tgt = parse_yml_target(info.get("yml", ""))
            if tgt and tgt[0].lower() == board.owner.lower() and tgt[1] == board.number:
                out.append(repo)
        return out

    def list_open_issues(self, repo: str):
        return [(n, nid) for n, nid, kind in self.repos[repo]["issues"] if kind == "Issue"]

    def _check(self):
        if self.rate_limit_writes > 0:
            self.rate_limit_writes -= 1
            raise GhRateLimit("injected rate limit")
        if self.fail_writes:
            raise GhError("injected failure")

    def set_item_fields(self, board, item, iteration_id):
        self._check()
        self._live_item(board, item).iteration_id = iteration_id
        self.writes.append(("item", board.ref, item.key, iteration_id))

    def update_iteration_config(self, board, iterations):
        self._check()
        live = self._live(board)
        old = {i.id: i for i in live.iterations}
        new = []
        for it in sorted(iterations, key=lambda i: i.start):
            if it.id and not it.id.startswith("new:"):
                new.append(Iteration(it.id, it.title, it.start, it.duration))
            else:
                new.append(Iteration(f"it-{it.start.isoformat()}", it.title, it.start, it.duration))
        live.iterations = new
        self.writes.append(("iterations", board.ref, [i.start.isoformat() for i in new if i.id not in old]))

    def add_item_backlog(self, board, content_node_id):
        self._check()
        live = self._live(board)
        repo, number = content_node_id.split("|")
        it = Item(item_id=f"PVTI_{repo}_{number}", kind="Issue", repo=repo, number=int(number), node_id=content_node_id,
                  state="OPEN", status="Backlog", position=len(live.items))  # 足した物は盤の一番下
        live.items.append(it)
        self.writes.append(("add", board.ref, it.key))
        return it.item_id

    def set_description(self, board, text):
        self._check()
        self._live(board).description = text
        self.writes.append(("description", board.ref, text))

    def create_status_update(self, board, body, start, target, status):
        self._check()
        self.status_updates.setdefault(board.ref, []).insert(0, body)
        self.writes.append(("status_update", board.ref, body.splitlines()[0]))

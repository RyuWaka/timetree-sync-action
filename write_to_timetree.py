#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
write_to_timetree.py

書き込みキュー用 Google カレンダーの未処理予定を、TimeTree Web 版の
内部 API で TimeTree に作成するスクリプト（GitHub Actions 用）。

仕組み:
  1. サービスアカウントで QUEUE_CALENDAR_ID のカレンダーを読む
  2. 説明欄に処理済みマーカー [timetree_event_id: ...] が無い予定を対象にする
  3. TimeTree にログインし、内部 API で予定を作成する
  4. 作成に成功したら、Google 側の予定の説明欄にマーカーを書き戻す
     （次回以降は二重作成しない）

認証情報はすべて環境変数から読む（ファイルやコードに書かない）:
  GOOGLE_SERVICE_ACCOUNT_JSON  サービスアカウント鍵 JSON の中身そのもの
  QUEUE_CALENDAR_ID            キュー用 Google カレンダーの ID
  TIMETREE_EMAIL               TimeTree のメールアドレス
  TIMETREE_PASSWORD            TimeTree のパスワード
  TIMETREE_CALENDAR_CODE       TimeTree カレンダーの Alias Code
                               （Web 版の URL /calendars/{code} の部分）
任意:
  TIMETREE_CALENDAR_ID         API 上の数値カレンダー ID を直接指定する場合のみ。
                               未指定なら /api/v1/calendars から Alias Code で解決する
  DEFAULT_TIMEZONE             予定にタイムゾーンが無い場合の既定値（既定: Asia/Tokyo）
  LOOKBACK_DAYS                何日前までの予定を対象にするか（既定: 7）
  LOOKAHEAD_DAYS               何日先までの予定を対象にするか（既定: 365）
  DRY_RUN                      "1" で TimeTree への作成もマーカー書き戻しもしない

TimeTree 内部 API の仕様は以下の公開実装・設計書から裏を取った:
  - acdcnow/Timetree-Import-for-Home-Assistant（README の Technical reference と
    Software Design Document §3.1 / §7.3: エンドポイント表、書き込みペイロード例、
    書き込み時ヘッダー、CSRF の取得元ページ）
  - eoleedi/TimeTree-Exporter（ログイン方式、X-Timetreea ヘッダー、カレンダーコード）
  - ap311036/timetree-mcp（サインインが PUT 1回であることの確認）

注意: TimeTree の内部 API は非公式で、仕様変更で予告なく動かなくなる可能性がある。
"""

import json
import logging
import os
import re
import sys
import time
import uuid as uuid_module
from datetime import date, datetime, time as dtime, timedelta, timezone

# ---------------------------------------------------------------------------
# 定数
# ---------------------------------------------------------------------------

TIMETREE_BASE = "https://timetreeapp.com"
TIMETREE_API = TIMETREE_BASE + "/api/v1"
# TimeTree API が要求するクライアント識別子（TimeTree-Exporter の const.py で確認）
TIMETREE_CLIENT_HEADER = "web/2.1.0/en"

# Google 側の説明欄に書き戻す処理済みマーカー
MARKER_RE = re.compile(r"\[timetree_event_id:\s*([^\]]+)\]")
MARKER_TEMPLATE = "[timetree_event_id: {event_id}]"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("write_to_timetree")


class TimeTreeError(Exception):
    """TimeTree 側のエラー（ログに状態と本文を出す）。"""


# ---------------------------------------------------------------------------
# 環境変数
# ---------------------------------------------------------------------------

def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"環境変数 {name} が設定されていません。終了します。")
    return value


# ---------------------------------------------------------------------------
# Google Calendar（キュー読み取り＋マーカー書き戻し）
# ---------------------------------------------------------------------------

def build_google_service():
    """サービスアカウントで Google Calendar API クライアントを作る。"""
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    raw = require_env("GOOGLE_SERVICE_ACCOUNT_JSON")
    try:
        info = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"GOOGLE_SERVICE_ACCOUNT_JSON が JSON として読めません: {exc}")
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/calendar"]
    )
    return build("calendar", "v3", credentials=creds, cache_discovery=False)


def list_queue_events(service, calendar_id: str):
    """キューカレンダーの対象期間の予定を返す（繰り返し予定は展開しない）。"""
    lookback = int(os.environ.get("LOOKBACK_DAYS", "7"))
    lookahead = int(os.environ.get("LOOKAHEAD_DAYS", "365"))
    now = datetime.now(timezone.utc)
    time_min = (now - timedelta(days=lookback)).isoformat()
    time_max = (now + timedelta(days=lookahead)).isoformat()

    events = []
    page_token = None
    while True:
        resp = (
            service.events()
            .list(
                calendarId=calendar_id,
                timeMin=time_min,
                timeMax=time_max,
                singleEvents=False,  # 繰り返し予定はシリーズのまま扱う（下で個別に警告）
                # orderBy="startTime" は singleEvents=True の時しか使えないため指定しない
                pageToken=page_token,
            )
            .execute()
        )
        events.extend(resp.get("items", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    # API 側で並べ替えできないので開始時刻順にソートする
    events.sort(key=lambda e: (e.get("start", {}).get("dateTime")
                               or e.get("start", {}).get("date") or ""))
    return events


def write_back_marker(service, calendar_id: str, event: dict, timetree_event_id: str):
    """Google 側の予定の説明欄末尾に処理済みマーカーを追記する。"""
    description = event.get("description", "") or ""
    if MARKER_RE.search(description):
        return  # 既にマーカーがある（通常ここには来ない）
    new_description = (description.rstrip() + "\n" if description.strip() else "") \
        + MARKER_TEMPLATE.format(event_id=timetree_event_id)
    service.events().patch(
        calendarId=calendar_id,
        eventId=event["id"],
        body={"description": new_description},
    ).execute()


# ---------------------------------------------------------------------------
# TimeTree 内部 API クライアント
# ---------------------------------------------------------------------------

class TimeTreeClient:
    def __init__(self, email: str, password: str, calendar_code: str):
        # 通常の HTTP クライアントは TimeTree のアンチボット層に 422 で
        # 拒否されるため、ブラウザ風 TLS フィンガープリントの curl_cffi を使う
        # （acdcnow 版 SDD: TimeTreeApi(impersonate="firefox135") で確認）。
        from curl_cffi import requests as cffi_requests

        self._session = cffi_requests.Session(impersonate="firefox135")
        self._email = email
        self._password = password
        self.calendar_code = calendar_code
        self.calendar_id = os.environ.get("TIMETREE_CALENDAR_ID", "").strip() or None
        self._csrf_token = None
        self._label_id = None

    # -- 認証 ---------------------------------------------------------------

    def login(self):
        """PUT /api/v1/auth/email/signin でログインし _session_id Cookie を得る。"""
        # 動作確認済みの実装（porinpi 版が内包する timetree_exporter、
        # acdcnow 版、timetree-mcp の3実装すべて一致）:
        # - メールアドレスのフィールド名は "email" ではなく "uid"
        # - uuid はハイフンなし32桁16進数（uuid4().hex）
        # フィールド名を間違えると 400 / code -403 "failed to api request" になる。
        payload = {
            "uid": self._email,
            "password": self._password,
            "uuid": uuid_module.uuid4().hex,
        }
        resp = self._session.put(
            f"{TIMETREE_API}/auth/email/signin",
            json=payload,
            headers={
                "X-Timetreea": TIMETREE_CLIENT_HEADER,
                "Content-Type": "application/json",
            },
            timeout=30,
        )
        if resp.status_code != 200:
            body = resp.text[:500]
            # acdcnow 版 README: エラーコード -702 は「短時間に試行しすぎて
            # 一時ブロック」。この場合は間隔を空けて再実行すること。
            if "-702" in body:
                raise TimeTreeError(
                    "TimeTree のサインインが一時ブロックされています（-702）。"
                    "数分待ってから再実行してください。"
                )
            raise TimeTreeError(
                f"TimeTree へのサインインに失敗しました: status={resp.status_code} body={body}"
            )
        if "_session_id" not in self._session.cookies:
            # Cookie 名が取れない実装差異に備え、レスポンス自体は成功扱いで続行し、
            # 後続リクエストの 401 で検出する。
            log.warning("_session_id Cookie が確認できませんでした（続行します）")
        log.info("TimeTree にサインインしました")

    # -- カレンダー解決 -------------------------------------------------------

    def resolve_calendar_id(self):
        """Alias Code から API 上の数値カレンダー ID を解決する。

        GET /api/v1/calendars?since=0 の各カレンダーは id（数値）と
        alias_code（Web URL のコード）を持つ（acdcnow 版 README/SDD で確認）。
        TIMETREE_CALENDAR_CODE は Alias Code なので、alias_code が一致する
        カレンダーの id を使う。
        """
        if self.calendar_id:
            log.info("カレンダー ID は環境変数で指定済み: %s", self.calendar_id)
            return
        resp = self._session.get(
            f"{TIMETREE_API}/calendars?since=0",
            headers={"X-Timetreea": TIMETREE_CLIENT_HEADER},
            timeout=30,
        )
        if resp.status_code != 200:
            raise TimeTreeError(
                f"カレンダー一覧の取得に失敗しました: status={resp.status_code} body={resp.text[:500]}"
            )
        calendars = resp.json().get("calendars", [])
        for cal in calendars:
            if str(cal.get("alias_code")) == self.calendar_code:
                self.calendar_id = cal.get("id")
                log.info(
                    "カレンダーを解決しました: name=%s id=%s alias_code=%s",
                    cal.get("name"), self.calendar_id, self.calendar_code,
                )
                return
        available = [
            f"{c.get('name')}(alias_code={c.get('alias_code')}, id={c.get('id')})"
            for c in calendars
        ]
        raise TimeTreeError(
            f"Alias Code '{self.calendar_code}' に一致するカレンダーが見つかりません。"
            f"アカウントのカレンダー: {available}"
        )

    # -- CSRF トークン --------------------------------------------------------

    def fetch_csrf_token(self):
        """予定作成ページの HTML から CSRF トークンを抜き出す。

        取得元: GET /calendars/{alias_code}/events/new
        （acdcnow 版 README / SDD §3.1: regex on `csrf-token`）
        """
        url = f"{TIMETREE_BASE}/calendars/{self.calendar_code}/events/new"
        resp = self._session.get(url, timeout=30)
        if resp.status_code != 200:
            raise TimeTreeError(
                f"CSRF トークン取得ページの取得に失敗しました: status={resp.status_code}"
            )
        html = resp.text
        patterns = [
            r'<meta[^>]+name="csrf-token"[^>]+content="([^"]+)"',
            r'<meta[^>]+content="([^"]+)"[^>]+name="csrf-token"',
            r'"csrf-token"\s*:\s*"([^"]+)"',
            r'csrf-token[^>]{0,80}?content="([^"]+)"',
        ]
        for pattern in patterns:
            m = re.search(pattern, html)
            if m:
                self._csrf_token = m.group(1)
                return
        raise TimeTreeError(
            "予定作成ページから CSRF トークンが見つかりませんでした。"
            "TimeTree Web の仕様が変わった可能性があります。"
        )

    # -- ラベル ---------------------------------------------------------------

    def fetch_default_label_id(self):
        """カレンダーの先頭ラベルの ID を返す（ペイロードの label_id 用）。

        GET /api/v1/calendar/{id}/labels（acdcnow 版 README のエンドポイント表）
        TODO(未確認): label_id が必須かどうか、既定値として何が正しいかは
        原文コードで確認できていない。SDD §7.3 の作成ペイロード例では
        label_id: 1 が使われているため、取得できない場合は 1 にフォールバックする。
        """
        if self._label_id is not None:
            return self._label_id
        try:
            resp = self._session.get(
                f"{TIMETREE_API}/calendar/{self.calendar_id}/labels",
                headers={"X-Timetreea": TIMETREE_CLIENT_HEADER},
                timeout=30,
            )
            if resp.status_code == 200:
                labels = resp.json().get("labels", [])
                if labels:
                    self._label_id = labels[0].get("id", 1)
                    log.info("label_id はカレンダーの先頭ラベルを使用: %s", self._label_id)
                    return self._label_id
            log.warning("ラベル一覧が取得できませんでした。label_id=1 を使います")
        except Exception as exc:  # noqa: BLE001 - フォールバックが目的なので広く受ける
            log.warning("ラベル取得で例外が発生しました（label_id=1 で続行）: %s", exc)
        self._label_id = 1
        return self._label_id

    # -- 予定作成 -------------------------------------------------------------

    def _write_headers(self):
        """書き込みリクエスト用のブラウザ風ヘッダー（acdcnow 版 SDD §3.1）。"""
        return {
            "X-CSRF-Token": self._csrf_token,
            "X-Timetreea": TIMETREE_CLIENT_HEADER,
            "Content-Type": "application/json",
            "Origin": TIMETREE_BASE,
            "Referer": f"{TIMETREE_BASE}/calendars/{self.calendar_code}/events/new",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
        }

    def create_event(self, payload: dict) -> str:
        """POST /api/v1/calendar/{id}/event で予定を作成し、作成された uuid を返す。

        失敗時は CSRF を取り直して 1 回だけリトライし、401 の場合は
        再ログインしてからリトライする（acdcnow 版の実装方針に合わせた）。
        """
        url = f"{TIMETREE_API}/calendar/{self.calendar_id}/event"
        last_error = None
        for attempt in (1, 2):
            if self._csrf_token is None or attempt == 2:
                self.fetch_csrf_token()
            resp = self._session.post(
                url, json=payload, headers=self._write_headers(), timeout=30
            )
            if resp.status_code in (200, 201):
                return self._extract_uuid(resp)
            last_error = f"status={resp.status_code} body={resp.text[:500]}"
            log.warning("予定作成に失敗しました（試行 %d）: %s", attempt, last_error)
            if resp.status_code == 401 and attempt == 1:
                log.info("セッション切れの可能性があるため再ログインします")
                self.login()
        raise TimeTreeError(f"予定作成に失敗しました: {last_error}")

    @staticmethod
    def _extract_uuid(resp) -> str:
        """作成レスポンスから予定の uuid を取り出す。

        TODO(未確認): 作成レスポンス JSON の正確な形（uuid の格納場所）は
        原文コードで確認できていない。トップレベル／event 配下の両方を探し、
        見つからない場合は空文字を返す（呼び出し側はマーカーに 'unknown' を書く）。
        """
        try:
            data = resp.json()
        except ValueError:
            return ""
        if not isinstance(data, dict):
            return ""
        for container in (data, data.get("event") or {}, data.get("data") or {}):
            if isinstance(container, dict) and container.get("uuid"):
                return str(container["uuid"])
        return ""


# ---------------------------------------------------------------------------
# Google 予定 → TimeTree ペイロード変換
# ---------------------------------------------------------------------------

def _epoch_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def build_payload(google_event: dict, label_id: int, default_tz: str) -> dict:
    """Google Calendar の予定を TimeTree の作成ペイロードに変換する。

    ペイロードの形は acdcnow 版 SDD §7.3 の作成例に合わせる:
      title / all_day / start_at / start_timezone / end_at / end_timezone /
      label_id / note / location / attendees / recurrences / alerts /
      attachment{virtual_user_attendees} / category

    終日予定: TimeTree は UTC 0 時・終了日は「含む」表記（1 日だけの予定は
    start_at == end_at）。Google は終了日が「含まない」表記なので 1 日引く。
    """
    start = google_event.get("start", {})
    end = google_event.get("end", {})
    title = google_event.get("summary", "") or "（無題）"
    note = MARKER_RE.sub("", google_event.get("description", "") or "").strip()
    location = google_event.get("location", "") or ""

    base = {
        "title": title,
        "label_id": label_id,
        "note": note,
        "location": location,
        "attendees": [],
        "recurrences": [],
        "alerts": [],
        "attachment": {"virtual_user_attendees": []},
        "category": 1,  # 1 = 通常の予定（2 = メモ）
    }

    if "date" in start:
        # 終日予定
        start_date = date.fromisoformat(start["date"])
        end_date_exclusive = date.fromisoformat(end.get("date", start["date"]))
        end_date_inclusive = end_date_exclusive - timedelta(days=1)
        if end_date_inclusive < start_date:
            end_date_inclusive = start_date
        base.update(
            {
                "all_day": True,
                "start_at": _epoch_ms(
                    datetime.combine(start_date, dtime.min, tzinfo=timezone.utc)
                ),
                "start_timezone": "UTC",
                "end_at": _epoch_ms(
                    datetime.combine(end_date_inclusive, dtime.min, tzinfo=timezone.utc)
                ),
                "end_timezone": "UTC",
            }
        )
    else:
        # 時刻指定予定
        start_dt = datetime.fromisoformat(start["dateTime"].replace("Z", "+00:00"))
        end_dt = datetime.fromisoformat(end["dateTime"].replace("Z", "+00:00"))
        tz_name = start.get("timeZone") or default_tz
        base.update(
            {
                "all_day": False,
                "start_at": _epoch_ms(start_dt),
                "start_timezone": tz_name,
                "end_at": _epoch_ms(end_dt),
                "end_timezone": end.get("timeZone") or tz_name,
            }
        )
    return base


# ---------------------------------------------------------------------------
# メイン処理
# ---------------------------------------------------------------------------

def main() -> int:
    queue_calendar_id = require_env("QUEUE_CALENDAR_ID")
    email = require_env("TIMETREE_EMAIL")
    password = require_env("TIMETREE_PASSWORD")
    calendar_code = require_env("TIMETREE_CALENDAR_CODE")
    default_tz = os.environ.get("DEFAULT_TIMEZONE", "Asia/Tokyo")
    dry_run = os.environ.get("DRY_RUN", "") == "1"

    service = build_google_service()
    events = list_queue_events(service, queue_calendar_id)
    log.info("キューカレンダーの予定: %d 件", len(events))

    pending = []
    for event in events:
        description = event.get("description", "") or ""
        if MARKER_RE.search(description):
            continue  # 処理済み
        if event.get("status") == "cancelled":
            continue
        pending.append(event)
    log.info("未処理の予定: %d 件", len(pending))

    if not pending:
        log.info("作成する予定はありません")
        return 0

    if dry_run:
        for event in pending:
            log.info(
                "[DRY_RUN] 作成予定: %s (%s)",
                event.get("summary"), event.get("start"),
            )
        return 0

    client = TimeTreeClient(email, password, calendar_code)
    client.login()
    client.resolve_calendar_id()
    label_id = client.fetch_default_label_id()

    created = 0
    failed = 0
    for event in pending:
        title = event.get("summary", "")
        if event.get("recurrence"):
            # TODO(未対応): 繰り返し予定の recurrences 変換は未実装。
            # 二重作成を避けるため、初版では作成せずログだけ出す。
            log.warning(
                "繰り返し予定は未対応のためスキップします: %s (google_event_id=%s)",
                title, event.get("id"),
            )
            continue
        try:
            payload = build_payload(event, label_id, default_tz)
            timetree_event_id = client.create_event(payload)
            marker_id = timetree_event_id or "unknown"
            if not timetree_event_id:
                log.warning(
                    "作成レスポンスから uuid が取れませんでした。"
                    "マーカーには unknown を書きます: %s", title,
                )
            write_back_marker(service, queue_calendar_id, event, marker_id)
            created += 1
            log.info("作成しました: %s (timetree_event_id=%s)", title, marker_id)
        except Exception as exc:  # noqa: BLE001 - 1 件の失敗で全体を止めない
            failed += 1
            log.error("作成に失敗しました: %s : %s", title, exc)
        time.sleep(1)  # TimeTree 側のレート制限に配慮

    log.info("完了: 作成 %d 件 / 失敗 %d 件", created, failed)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

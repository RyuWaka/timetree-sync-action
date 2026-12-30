from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import ClassVar
from zoneinfo import ZoneInfo


@dataclass
class Event:
    SYNC_SOURCE: ClassVar[str] = "timetree-sync-action"
    MY_USER_ID: ClassVar[int | None] = 1068842340  # 若山竜己
    PARTNER_USER_ID: ClassVar[int | None] = 20220287  # 聖菜
    GRAY_COLOR_ID: ClassVar[str] = "8"  # Graphite（グレー）
    RED_COLOR_ID: ClassVar[str] = "11"  # Tomato（赤）
    PEACOCK_COLOR_ID: ClassVar[str] = "7"  # Peacock（ピーコック）

    id: str
    title: str
    start: datetime
    end: datetime
    all_day: bool
    location: str | None = None
    description: str | None = None
    attendees: list | None = None

    @classmethod
    def from_timetree(cls, event: dict):
        start_tz = ZoneInfo(event["start_timezone"])
        end_tz = ZoneInfo(event["end_timezone"])

        return cls(
            id=event["id"],
            title=event["title"],
            start=datetime.fromtimestamp(
                event["start_at"] / 1000,
                tz=start_tz,
            ),
            end=datetime.fromtimestamp(
                event["end_at"] / 1000,
                tz=end_tz,
            ),
            all_day=event["all_day"],
            attendees=event.get("attendees") or None,
            location=event.get("location") or None,
            description=event.get("note") or None,        
        )

    def to_google(self, calendar_code: str) -> dict:
        event = {
            "summary": self.title,
            "extendedProperties": {
                "private": {
                    "sync_source": self.SYNC_SOURCE,
                    "timetree_calendar_code": calendar_code,
                    "timetree_id": self.id,
                }
            },
        }

        if self.all_day:
            event["start"] = {
                "date": self.start.strftime("%Y-%m-%d"),
            }
            event["end"] = {
                "date": (self.end + timedelta(days=1)).strftime("%Y-%m-%d"),
            }
        else:
            event["start"] = {
                "dateTime": self.start.isoformat(),
                "timeZone": "Asia/Tokyo",
            }
            event["end"] = {
                "dateTime": self.end.isoformat(),
                "timeZone": "Asia/Tokyo",
            }

        # 参加メンバーによる色分け: 二人とも参加=赤、自分だけ・未設定=ピーコック、自分が入っていない=グレー
        if self.attendees and self.MY_USER_ID and self.MY_USER_ID not in self.attendees:
            event["colorId"] = self.GRAY_COLOR_ID
        elif (
            self.attendees
            and self.PARTNER_USER_ID
            and self.PARTNER_USER_ID in self.attendees
        ):
            event["colorId"] = self.RED_COLOR_ID
        else:
            event["colorId"] = self.PEACOCK_COLOR_ID
        if self.location:                      
            event["location"] = self.location

        if self.description:
            event["description"] = self.description

        return event

    def equals_google(self, google_event: dict, calendar_code: str) -> bool:
        google = self.to_google(calendar_code)

        return (
            google.get("summary") == google_event.get("summary")
            and google.get("location") == google_event.get("location")
            and google.get("description") == google_event.get("description")
            and google.get("start") == google_event.get("start")
            and google.get("end") == google_event.get("end")
            and google.get("colorId") == google_event.get("colorId")
        )

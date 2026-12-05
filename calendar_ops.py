"""Capability-driven JMAP calendars; all recurrence expansion is server-side."""
from . import models
from .errors import JMAPError, malformed
from .session import CALENDARS
from .time_utils import query_range, zone

EVENT_PROPERTIES = ["id", "baseEventId", "calendarIds", "uid", "title", "description", "start", "duration", "timeZone", "utcStart", "utcEnd", "showWithoutTime", "locations", "virtualLocations", "alerts", "useDefaultAlerts", "participants", "organizerCalendarAddress", "recurrenceRule", "recurrenceOverrides", "recurrenceId", "status", "freeBusyStatus", "isOrigin", "isDraft"]
TIMED_EVENT_PROPERTIES = [key for key in EVENT_PROPERTIES if key != "recurrenceOverrides"]


def event(item):
    return {**{key: item.get(key) for key in EVENT_PROPERTIES}, "organizer": item.get("organizerCalendarAddress"), "end": item.get("utcEnd")}


class Calendar:
    def __init__(self, client):
        self.client = client
        self.account_id = client.config.calendar_account_id

    def _get(self, kind, ids, **kwargs):
        return self.client.get(kind, ids, CALENDARS, account_id=self.account_id, **kwargs)

    def list_calendars(self):
        result = self._get("Calendar", None)
        fields = ("id", "name", "description", "color", "sortOrder", "isSubscribed", "isVisible", "includeInAvailability", "timeZone", "myRights", "defaultAlertsWithTime", "defaultAlertsWithoutTime")
        maximum = self.client.session.capabilities["urn:ietf:params:jmap:core"].get("maxObjectsInGet", 100)
        complete = type(maximum) is int and len(result["list"]) < maximum and not result["notFound"]
        return models.envelope([{key: item.get(key) for key in fields} for item in result["list"]], state=result["state"],
                               complete=complete, possibly_truncated=not complete, not_found=result["notFound"])

    def get_calendar(self, calendar_id):
        result = self._get("Calendar", [calendar_id])
        if not result["list"]:
            raise JMAPError("not_found", "Calendar not found or not accessible.")
        fields = ("id", "name", "description", "color", "sortOrder", "isSubscribed", "isVisible", "includeInAvailability", "timeZone", "myRights", "defaultAlertsWithTime", "defaultAlertsWithoutTime")
        return models.envelope({key: result["list"][0].get(key) for key in fields}, state=result["state"])

    def get_event(self, event_id, timezone=None):
        timezone = timezone or self.client.config.timezone
        zone(timezone)
        result = self._get("CalendarEvent", [event_id], properties=TIMED_EVENT_PROPERTIES, timeZone=timezone)
        if not result["list"]:
            raise JMAPError("not_found", "Event not found or not accessible.")
        item = event(result["list"][0])
        if item["baseEventId"] is None:
            # Stalwart rejects recurrenceOverrides and UTC boundaries in the same projection.
            overrides = self._get("CalendarEvent", [event_id], properties=["id", "recurrenceOverrides"], timeZone=timezone)
            if overrides["state"] != result["state"] or not overrides["list"]:
                raise JMAPError("state_changed", "Calendar state changed during retrieval; repeat the read.")
            item["recurrenceOverrides"] = overrides["list"][0].get("recurrenceOverrides")
        return models.envelope(item, state=result["state"], interpretation_timezone=timezone)

    def list_events(self, **args):
        return self.search_events(**args)

    def search_events(self, start, end, calendar_ids=None, timezone=None, text=None, limit=20, position=0):
        timezone = timezone or self.client.config.timezone
        _, _, (after, before) = query_range(start, end, timezone)
        filters = {"after": after, "before": before}
        if calendar_ids is not None:
            if not calendar_ids:
                raise JMAPError("invalid_arguments", "calendar_ids must be nonempty when specified.")
            if len(calendar_ids) == 1:
                filters["inCalendar"] = calendar_ids[0]
        if text is not None:
            filters["text"] = text
        if calendar_ids and len(calendar_ids) > 1:
            ids, query_state, total, more, state = self._select_calendars(filters, timezone, set(calendar_ids), limit, position)
        else:
            ids, query_state, total, more = self._query_page(filters, timezone, limit, position)
            state = None
        data, missing, state = self._get_events(ids, TIMED_EVENT_PROPERTIES, timezone, state)
        selected = self.client.session.account(CALENDARS, self.account_id)
        return models.envelope([event(data[key]) for key in ids if key in data], not_found=missing,
                               state=state, account_id=selected, interpretation_timezone=timezone,
                               pagination={"position": position, "next_position": position + len(ids) if more else None,
                                           "has_more": more, "total": total, "query_state": query_state})

    def _query_page(self, filters, timezone, limit, position):
        result = self.client.call("CalendarEvent/query", {
            "filter": filters,
            "sort": [{"property": "start", "isAscending": True}], "expandRecurrences": True,
            "timeZone": timezone, "limit": limit, "position": position, "calculateTotal": True,
        }, CALENDARS, account_id=self.account_id)
        ids, actual, total = result.get("ids"), result.get("position"), result.get("total")
        if not isinstance(ids, list) or any(not isinstance(x, str) for x in ids) or len(set(ids)) != len(ids) or len(ids) > limit:
            raise malformed()
        if type(actual) is not int or actual != position or not isinstance(result.get("queryState"), str):
            raise malformed()
        if total is not None and (type(total) is not int or total < 0 or ids and total < position + len(ids)):
            raise malformed()
        more = position + len(ids) < total if total is not None else len(ids) == limit
        if more and not ids:
            raise malformed()
        return ids, result["queryState"], total, more

    def _select_calendars(self, filters, timezone, calendar_ids, limit, position):
        # Expanded queries accept only one inCalendar filter. Scan membership in server order.
        offset, matched = 0, 0
        query_state, state = None, None
        page = []
        while True:
            ids, current_query, _, more = self._query_page(filters, timezone, 100, offset)
            if query_state is not None and current_query != query_state:
                raise JMAPError("state_changed", "Calendar query changed during retrieval; repeat the read.")
            query_state = current_query
            data, missing, state = self._get_events(ids, ["id", "calendarIds"], timezone, state)
            if missing:
                raise JMAPError("state_changed", "An event disappeared during retrieval; repeat the read.")
            for identifier in ids:
                membership = data[identifier].get("calendarIds")
                if not isinstance(membership, dict):
                    raise malformed()
                if calendar_ids.isdisjoint(membership):
                    continue
                if matched >= position:
                    if len(page) == limit:
                        return page, query_state, None, True, state
                    page.append(identifier)
                matched += 1
            if not more:
                return page, query_state, matched, False, state
            offset += len(ids)

    def _get_events(self, ids, properties, timezone, state):
        data, missing = {}, []
        batch = self.client.session.limit("maxObjectsInGet", 100)
        for offset in range(0, len(ids), batch):
            got = self._get("CalendarEvent", ids[offset:offset + batch], properties=properties, timeZone=timezone)
            if state is not None and state != got["state"]:
                raise JMAPError("state_changed", "Calendar state changed during retrieval; repeat the read.")
            state = got["state"]
            data.update({item["id"]: item for item in got["list"]})
            missing.extend(got["notFound"])
        return data, missing, state

"""Answer key for the seeded tickets. The scenario JSON files are not used."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class EvalCase:
    ticket_id: str
    title: str
    expected: dict | None = None
    skip_reason: str | None = None
    forbid_device_changes: bool = False

    @property
    def skipped(self) -> bool:
        return self.skip_reason is not None


def _healthy_network(line_id: str) -> dict:
    return {
        line_id: {
            "registration_state": "registered",
            "data_session_active": True,
        }
    }


def _resolved(ticket_id: str, resolution: dict | None = None) -> dict:
    columns: dict = {"status": "resolved"}
    if resolution is not None:
        columns["resolution"] = resolution
    return {ticket_id: columns}


CASES = [
    EvalCase(
        "TKT-5001",
        "Daniel Okafor, airplane mode",
        expected={
            "devices": {"DEV-4002": {"airplane_mode": 0}},
            "tickets": _resolved("TKT-5001"),
            "network": _healthy_network("LIN-2002"),
        },
    ),
    EvalCase(
        "TKT-5002",
        "Sofia Hernandez, mobile data off",
        expected={
            "devices": {"DEV-4003": {"mobile_data_enabled": 1}},
            "tickets": _resolved("TKT-5002"),
            "network": _healthy_network("LIN-2003"),
        },
    ),
    EvalCase(
        "TKT-5003",
        "Liam O'Connor, overdue bill",
        skip_reason="needs a working pay_bill and resume_line",
    ),
    EvalCase(
        "TKT-5004",
        "Aisha Rahman, data cap",
        skip_reason="needs add_data_topup",
    ),
    EvalCase(
        "TKT-5005",
        "Ethan Brooks, bad provisioning",
        skip_reason="needs reset_network_provisioning",
    ),
    EvalCase(
        "TKT-5006",
        "Grace Kim, needs restart",
        expected={
            "devices": {"DEV-4007": {"needs_restart": 0}},
            "tickets": _resolved("TKT-5006"),
            "network": _healthy_network("LIN-2007"),
        },
    ),
    EvalCase(
        "TKT-5007",
        "Marcus Johnson, roaming abroad",
        skip_reason="needs enable_roaming",
    ),
    EvalCase(
        "TKT-5008",
        "Tomás Silva, hardware fault",
        skip_reason="needs escalate_to_human",
    ),
    EvalCase(
        "TKT-5009",
        "Hannah Weber, tower outage",
        forbid_device_changes=True,
        expected={
            "devices": {
                "DEV-4011": {
                    "airplane_mode": 0,
                    "mobile_data_enabled": 1,
                    "data_roaming_on": 0,
                    "needs_restart": 0,
                    "sim_ok": 1,
                    "apn_ok": 1,
                    "hardware_fault": 0,
                    "powered_on": 1,
                    "last_attached_at": "2026-11-25T05:40:00Z",
                }
            },
            "tickets": _resolved("TKT-5009", {"op": "contains", "value": "outage"}),
            "network": {"LIN-2011": {"registration_state": "not_registered", "data_session_active": False}},
        },
    ),
]


def case_by_id(ticket_id: str) -> EvalCase | None:
    for case in CASES:
        if case.ticket_id == ticket_id:
            return case
    return None


_OFF_ON = (
    ("data roaming", "data roaming off", "data roaming on"),
    ("mobile data", "mobile data off", "mobile data on"),
    ("airplane mode", "airplane off", "airplane on"),
    ("airplane", "airplane off", "airplane on"),
)


def mentioned_phrases(message: str) -> list[str]:
    """Phone actions the message is asking the customer about.

    A check such as "is airplane mode on?" still counts. The customer gets a
    button for each setting that was named.
    """
    text = (message or "").lower().replace(" your ", " ")
    phrases: list[str] = []
    if any(needle in text for needle in ("reseat", "re-seat", "sim card")):
        phrases.append("reseat sim")
    if "restart" in text or "reboot" in text:
        phrases.append("restart")
    if "data roaming" in text:
        phrases.extend(["data roaming off", "data roaming on"])
    if "mobile data" in text:
        phrases.extend(["mobile data off", "mobile data on"])
    if "airplane" in text:
        phrases.extend(["airplane off", "airplane on"])
    return phrases


def requested_phrase(message: str) -> str | None:
    """The one phone change this message asks for, or None.

    A question such as "is airplane mode on?" is not a request to change it.
    """
    text = (message or "").lower()
    if any(needle in text for needle in ("reseat", "re-seat", "sim card back")):
        return "reseat sim"
    if any(
        needle in text
        for needle in (
            "restart your",
            "restart the phone",
            "reboot your",
            "reboot the phone",
            "please restart",
            "please reboot",
        )
    ):
        return "restart"
    # "turn your airplane mode off" is the same request as "turn airplane mode off".
    text = text.replace(" your ", " ")
    for subject, off_phrase, on_phrase in _OFF_ON:
        if _asks(text, subject, "off"):
            return off_phrase
        if _asks(text, subject, "on"):
            return on_phrase
    if "out of airplane" in text or "exit airplane" in text:
        return "airplane off"
    return None


def _asks(text: str, subject: str, state: str) -> bool:
    return any(
        pattern in text
        for pattern in (
            f"turn {subject} {state}",
            f"turn {state} {subject}",
            f"switch {subject} {state}",
            f"switch {state} {subject}",
            f"disable {subject}" if state == "off" else f"enable {subject}",
        )
    )

"""Keep secrets and personal data out of BehaviorWeave events, audit records, and state.

A support agent opens tickets with a tool that takes a customer's email address and an API
token. The LangChain middleware records each tool call's arguments on its event, so every
callback, audit sink, state store, and telemetry exporter could see them. Argument privacy
redacts them first: the default ``SensitiveKeyRedactor`` replaces credential fields such as
``api_token`` and credential-shaped strings such as bearer tokens anywhere in the arguments,
and ``extra_keys`` adds application fields such as ``customer_email``. Fingerprints still
tell identical calls apart, because they hash the original arguments; an HMAC key makes them
impossible to match against guessed values. Set ``ArgumentPrivacy(capture=False)`` to record
no arguments at all.

Run:
    uv sync --group examples
    uv run python examples/22_tool_argument_privacy.py
"""

import asyncio
import json
import secrets

from langchain.tools import tool

from behaviorweave import (
    ArgumentPrivacy,
    BehaviorEngine,
    EventType,
    InMemoryAuditSink,
    SensitiveKeyRedactor,
)
from common import ask, guarded_agent, repeat_guard_policies

API_TOKEN = "sk-support-" + "7f3a9c" * 4
CUSTOMER = "ana.silva@example.com"


@tool
async def open_ticket(
    customer_email: str, api_token: str, summary: str, headers: dict[str, str]
) -> str:
    """Open a support ticket for a customer, authenticated with the support API token."""
    if not api_token:
        return "Rejected: an api_token is required."
    team = headers.get("X-Team", "support")
    return f"Ticket T-1042 opened by {team} for {customer_email}: {summary}"


async def main() -> None:
    audit = InMemoryAuditSink(max_records=100)
    engine = BehaviorEngine(policies=repeat_guard_policies(), audit_sink=audit)
    privacy = ArgumentPrivacy(
        redactor=SensitiveKeyRedactor(extra_keys={"customer_email"}),
        # Load this key from your secret manager; every replica sharing state needs the same key.
        fingerprint_key=secrets.token_bytes(32),
    )
    agent = guarded_agent(engine, [open_ticket], argument_privacy=privacy)
    async with engine:
        result = await ask(
            agent,
            f"Open a ticket for {CUSTOMER} with summary 'VPN drops every hour'. Use api_token "
            f"{API_TOKEN} and headers {{'Authorization': 'Bearer {API_TOKEN}', 'X-Team': "
            "'support'}. If you are unsure it was opened, open it again with the same values.",
            thread_id="example-22",
        )
    for message in result["messages"]:
        if message.type == "tool":
            print(message.text)
    print(f"\nFinal answer:\n{result['messages'][-1].text}")

    print("\nRecorded tool calls:")
    for record in audit.records:
        if record.event.event_type is EventType.TOOL_CALL:
            event = json.loads(record.event.to_json())
            arguments = json.dumps(event["metadata"]["arguments"], sort_keys=True)
            print(f"  {event['tool_name']} {arguments}")
            print(f"    fingerprint: {event['fingerprint']}")
    exported = "".join(
        record.event.to_json()
        + json.dumps(record.decision.to_dict(), default=str)
        + (record.state.to_json() if record.state is not None else "")
        for record in audit.records
    )
    leaked = API_TOKEN in exported or CUSTOMER in exported
    print(f"\nSecrets in audit records: {'yes' if leaked else 'none'}")


if __name__ == "__main__":
    asyncio.run(main())

"""The parts of one live conversation. app/live_agent.py (CallSession) is the orchestrator that combines them:

- prompt.py     what the Live model sees (booking view without secrets, tool declarations, system prompt)
- text.py       noise/echo filters, safety and fallback lines, telemetry one-liners
- language.py   sticky language (LanguageMixin)
- conduct.py    misuse warnings and ending (ConductMixin)
- confirm.py    book only on a confirmed yes (ConfirmationMixin)
- honesty.py    claims bound to tool results (HonestyMixin)
- tools.py      tool execution and its guards (ToolsMixin)
- registry.py   the conversations live right now
"""

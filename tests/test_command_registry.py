import command_registry


def test_command_registry_filters_by_risk_and_category():
    # The witness used to be "/delete", which is deliberately no longer graded
    # dangerous: the console branch hard-codes `dry_run=True`, so no console
    # spelling reaches a real delete, and grading it dangerous was the inverse
    # half of the #47 mis-grading (see tests/test_command_grading.py). This
    # assertion is about the *filter*, not about /delete, so it now takes a
    # witness that is genuinely dangerous -- and one the #47 fix is what makes
    # correct: /setaccount fronts admin_set_account, which is in _DANGEROUS.
    dangerous = command_registry.format_commands("dangerous")
    assert "/setaccount" in dangerous
    assert "/delete" not in dangerous
    assert "filesystem" in command_registry.format_commands("filesystem")


def test_command_registry_handles_no_matches():
    out = command_registry.format_commands("definitely-not-a-command")
    assert "(no matching commands)" in out


def test_command_registry_discovers_related_multiword_capabilities():
    task_commands = command_registry.format_commands("task checklist status")
    todo_commands = command_registry.format_commands("todo checklist status")
    fanout_commands = command_registry.format_commands("fanout model")
    agent_checklist_commands = command_registry.format_commands("agent checklist")

    assert "/task_list" in task_commands
    assert "/checklist_show" in task_commands
    assert "/task_list" in todo_commands
    assert "/model_fanout" in fanout_commands
    assert "/workbench_agent" in agent_checklist_commands


def test_command_registry_exposes_restart_safe_agent_controls():
    agents = command_registry.format_commands("agents")

    assert "/capacity" in agents
    assert "/agentcancel" in agents
    assert "/agentretry" in agents


def test_command_registry_describes_image_slash_as_generation_not_inspection():
    by_name = {entry["name"]: entry for entry in command_registry.COMMANDS}
    image_entry = by_name["/image"]
    assert image_entry["category"] == "creative"
    assert "generate" in image_entry["summary"].lower()
    assert "inspect a guarded image" not in image_entry["summary"].lower()
    for name in ("/image", "/img", "/gif"):
        assert "procedural" not in by_name[name]["summary"].lower()

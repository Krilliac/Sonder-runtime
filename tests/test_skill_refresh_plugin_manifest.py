from sonder_runtime.application.skill_refresh import SkillRevision, SkillTrust, refresh_decision


def test_skill_refresh_rejects_untrusted_and_tracks_digest_changes():
    candidate = SkillRevision("demo", "new", "1", SkillTrust.PROJECT)
    assert refresh_decision(None, candidate) == "install"
    assert refresh_decision(candidate, candidate) == "unchanged"
    assert not SkillRevision("bad", "x", "1", SkillTrust.UNTRUSTED).refresh_allowed()

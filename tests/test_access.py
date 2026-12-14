import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# Reza = 111 (admin+allowed), stranger = 999
os.environ["ADMIN_IDS"] = "111"
os.environ["ALLOWED_IDS"] = "111"
os.environ["PRIVATE_MODE"] = "1"

from app import access

def main():
    assert access.can_ask(111, "private"), "owner must be able to ask"
    assert not access.can_ask(999, "private"), "stranger must not ask"
    assert not access.can_ask(111, "group"), "bot must stay silent in groups"
    assert not access.can_ask(111, "supergroup"), "bot must stay silent in supergroups"
    assert access.can_see_sources(111, "private")
    assert not access.can_see_sources(999, "private"), "source list must not leak"
    assert access.can_add_source(111, "private")
    assert not access.can_add_source(999, "private")
    assert not access.can_add_source(111, "group")
    # fail-closed: no admins configured -> nobody can add sources
    os.environ["ADMIN_IDS"] = ""
    assert not access.can_add_source(111, "private"), "must fail closed without ADMIN_IDS"
    print("ACCESS TESTS PASSED")

if __name__ == "__main__":
    main()

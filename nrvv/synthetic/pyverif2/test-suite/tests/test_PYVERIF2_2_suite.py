import greeter


def _run(capsys, name):
    capsys.readouterr()
    greeter.Greeter.main([name])
    return capsys.readouterr().out


def test_world_prints_exact_greeting_line(capsys):
    assert _run(capsys, "World") == "Hello, World!\n"


def test_alice_prints_exact_greeting_line(capsys):
    assert _run(capsys, "Alice") == "Hello, Alice!\n"


def test_output_is_exactly_one_line(capsys):
    out = _run(capsys, "World")
    assert out.count("\n") == 1
    assert out.endswith("\n")
    assert out.splitlines() == ["Hello, World!"]

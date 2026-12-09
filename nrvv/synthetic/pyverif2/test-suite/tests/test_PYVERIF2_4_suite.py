import inspect

import greeter


def _run(capsys, name):
    capsys.readouterr()
    main = inspect.getattr_static(greeter.Greeter, "main")
    if isinstance(main, (staticmethod, classmethod)):
        greeter.Greeter.main([name])
    else:
        greeter.Greeter().main([name])
    return capsys.readouterr().out


def _check(out, name):
    expected = "Hello, " + name + "!"
    assert out in (expected + "\n", expected + "\r\n"), repr(out)


def test_world_prints_exactly_hello_world_line(capsys):
    _check(_run(capsys, "World"), "World")


def test_alice_prints_exactly_hello_alice_line(capsys):
    _check(_run(capsys, "Alice"), "Alice")


def test_output_is_single_line(capsys):
    out = _run(capsys, "World")
    assert out.splitlines() == ["Hello, World!"]
    assert out.endswith("\n")

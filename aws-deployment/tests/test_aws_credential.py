import pytest

from aws_credential import credential_session, parse_credential, refuse_root

KEY_ID = 'AKIAEXAMPLEKEYID0001'
SECRET = 'wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY'
TOKEN = 'IQoJb3JpZ2luX2VjEXAMPLE/TOKEN+=='


def test_two_parts_is_an_access_key():
    assert parse_credential(bytearray((KEY_ID + ':' + SECRET).encode())) == (KEY_ID, SECRET, None)


def test_three_parts_carry_a_session_token():
    assert parse_credential(bytearray((KEY_ID + ':' + SECRET + ':' + TOKEN).encode())) == (KEY_ID, SECRET, TOKEN)


def test_a_trailing_line_break_is_dropped():
    assert parse_credential(bytearray((KEY_ID + ':' + SECRET + '\r\n').encode())) == (KEY_ID, SECRET, None)


@pytest.mark.parametrize('raw', [KEY_ID, KEY_ID + ':' + SECRET + ':' + TOKEN + ':extra'])
def test_a_wrong_number_of_parts_is_refused_without_printing_the_value(raw):
    with pytest.raises(ValueError) as e:
        parse_credential(bytearray(raw.encode()))
    assert SECRET not in str(e.value) and KEY_ID not in str(e.value)


@pytest.mark.parametrize('raw,part', [(':' + SECRET, 'AccessKeyId'), (KEY_ID + ':', 'SecretAccessKey'),
                                      (KEY_ID + ':' + SECRET + ':', 'SessionToken')])
def test_an_empty_part_is_named(raw, part):
    with pytest.raises(ValueError) as e:
        parse_credential(bytearray(raw.encode()))
    assert part in str(e.value)


def test_the_session_is_built_in_memory_from_the_parts():
    made = {}

    def factory(**kwargs):
        made.update(kwargs)
        return 'session'

    assert credential_session(bytearray((KEY_ID + ':' + SECRET).encode()), 'eu-west-1', factory) == 'session'
    assert made == {'aws_access_key_id': KEY_ID, 'aws_secret_access_key': SECRET, 'aws_session_token': None,
                    'region_name': 'eu-west-1'}


def test_the_root_user_is_refused():
    with pytest.raises(ValueError):
        refuse_root('arn:aws:iam::111122223333:root')
    refuse_root('arn:aws:iam::111122223333:user/bootstrap-admin')
    refuse_root('arn:aws:sts::111122223333:assumed-role/AWSReservedSSO_AdministratorAccess_x/sergio')

# The AWS credential the Processor hands over from the Vault, and the boto3 session made from it.
#
# The Vault entry holds   AccessKeyId:SecretAccessKey               (an IAM user's access key)
#                    or   AccessKeyId:SecretAccessKey:SessionToken  (temporary credentials: IAM Identity Center's
#                                                                    "Access keys", an assumed role - they expire
#                                                                    by themselves)
# None of the three parts can contain a colon. The values are never printed: a message names only the part that is
# wrong. boto3 takes str, so the parts become immutable copies for the life of the process - the handed-over
# bytearray itself is still zeroed by the caller.

ROOT_SUFFIX = ':root'
PART_NAMES = ('AccessKeyId', 'SecretAccessKey', 'SessionToken')


def parse_credential(raw):
    """(access_key_id, secret_access_key, session_token or None) from the Vault value."""
    text = bytes(raw).strip(b'\r\n\t ').decode('utf-8')
    parts = text.split(':')
    if len(parts) not in (2, 3):
        raise ValueError('the Vault entry must hold AccessKeyId:SecretAccessKey or '
                         'AccessKeyId:SecretAccessKey:SessionToken, but it has ' + str(len(parts))
                         + ' colon-separated part(s) (the value is not printed)')
    for name, part in zip(PART_NAMES, parts):
        if not part.strip():
            raise ValueError('the Vault entry has an empty ' + name + ' (the value is not printed)')
    token = parts[2].strip() if len(parts) == 3 else None
    return parts[0].strip(), parts[1].strip(), token


def credential_session(raw, region, session_factory=None):
    """A boto3 session in memory - no profile, no env var, no file."""
    if session_factory is None:
        import boto3
        session_factory = boto3.Session
    key_id, secret, token = parse_credential(raw)
    return session_factory(aws_access_key_id=key_id, aws_secret_access_key=secret, aws_session_token=token,
                           region_name=region)


def assume_role_session(base_session, role_arn, session_name, seconds, session_factory=None):
    """A session of role_arn, assumed with base_session's credentials and kept in memory like them. The role's
    temporary credentials last `seconds` - set it to cover the Task's MH timeout."""
    if session_factory is None:
        import boto3
        session_factory = boto3.Session
    creds = base_session.client('sts').assume_role(RoleArn=role_arn, RoleSessionName=session_name,
                                                   DurationSeconds=seconds)['Credentials']
    return session_factory(aws_access_key_id=creds['AccessKeyId'], aws_secret_access_key=creds['SecretAccessKey'],
                           aws_session_token=creds['SessionToken'], region_name=base_session.region_name)


def refuse_root(caller_arn):
    """The account's root user is refused: its access key is the whole account, with no policy that can narrow it.
    An IAM user with AdministratorAccess does the same job and can be deleted afterwards."""
    if caller_arn.endswith(ROOT_SUFFIX):
        raise ValueError('the Vault entry is an access key of the account root user (' + caller_arn + ') - refused. '
                         'Use an IAM user with AdministratorAccess, or temporary credentials, instead')

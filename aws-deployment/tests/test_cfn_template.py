from cfn_template import kept_resources

TEMPLATE = """
Parameters:
  Deployment: { Type: String }
Conditions:
  Keep: !Equals [ !Ref Deployment, "prod" ]
Resources:
  Bucket:
    Type: AWS::S3::Bucket
    DeletionPolicy: Retain
    UpdateReplacePolicy: Retain
    Properties:
      BucketName: !Sub "mhdg-rg-${Deployment}-x"
  Key:
    Type: AWS::KMS::Key
    DeletionPolicy: RetainExceptOnCreate
  Cluster:
    Type: AWS::RDS::DBCluster
    Properties:
      KmsKeyId: !GetAtt Key.Arn
  Instance:
    Type: AWS::RDS::DBInstance
    DeletionPolicy: Delete
  Group:
    Type: AWS::Logs::LogGroup
    DeletionPolicy: !If [ Keep, Retain, Delete ]
  Topic:
    Type: AWS::SNS::Topic
"""


def test_yaml_with_short_form_tags_lists_what_a_deletion_leaves():
    assert kept_resources(TEMPLATE) == {
        'Bucket': ('AWS::S3::Bucket', 'Retain'),
        'Key': ('AWS::KMS::Key', 'RetainExceptOnCreate'),
        'Cluster': ('AWS::RDS::DBCluster', 'Snapshot'),
        'Group': ('AWS::Logs::LogGroup', 'conditional'),
    }


def test_a_json_template_comes_back_parsed_and_is_read_as_is():
    body = {'Resources': {'Db': {'Type': 'AWS::RDS::DBCluster', 'DeletionPolicy': 'Delete'},
                          'Logs': {'Type': 'AWS::Logs::LogGroup', 'DeletionPolicy': 'Retain'}}}
    assert kept_resources(body) == {'Logs': ('AWS::Logs::LogGroup', 'Retain')}


def test_the_loader_does_not_change_yaml_safe_load():
    import pytest
    import yaml
    with pytest.raises(yaml.constructor.ConstructorError):
        yaml.safe_load('x: !Ref y')

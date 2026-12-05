# What a deployed CloudFormation template says about deletion: which resources a stack deletion leaves behind.
#
# Read from the template the stack was deployed with (cloudformation get_template), so the list follows the templates
# instead of being written into the flow. YAML templates use short-form tags (!Ref, !Sub, !GetAtt, ...) that
# yaml.SafeLoader refuses; this module's own loader accepts every '!' tag and keeps its value, and stays a subclass so
# SafeLoader itself is not changed for anyone else in the process.

import yaml

# DeletionPolicy values that leave something behind. RetainExceptOnCreate keeps the resource on a delete that is not a
# rollback of the stack's creation - a shutdown is such a delete.
KEPT_POLICIES = ('Retain', 'RetainExceptOnCreate', 'Snapshot')


class CfnLoader(yaml.SafeLoader):
    pass


def _any_tag(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return {suffix: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {suffix: loader.construct_sequence(node, deep=True)}
    return {suffix: loader.construct_mapping(node, deep=True)}


CfnLoader.add_multi_constructor('!', _any_tag)


def load_template(body):
    """The template as a dict. boto3 hands a JSON template back already parsed and a YAML one as text."""
    if isinstance(body, dict):
        return body
    return yaml.load(body, Loader=CfnLoader) or {}


def kept_resources(body):
    """{logical id: (type, policy)} of every resource a deletion of the stack leaves behind.

    A cluster without a DeletionPolicy counts as Snapshot - CloudFormation's own default for AWS::RDS::DBCluster.
    A DeletionPolicy given by an intrinsic (!If ...) is not resolved here; it is reported as 'conditional'."""
    kept = {}
    for logical_id, resource in (load_template(body).get('Resources') or {}).items():
        if not isinstance(resource, dict):
            continue
        rtype = resource.get('Type')
        policy = resource.get('DeletionPolicy')
        if policy is None and rtype == 'AWS::RDS::DBCluster':
            policy = 'Snapshot'
        if isinstance(policy, str):
            if policy in KEPT_POLICIES:
                kept[logical_id] = (rtype, policy)
        elif policy is not None:
            kept[logical_id] = (rtype, 'conditional')
    return kept

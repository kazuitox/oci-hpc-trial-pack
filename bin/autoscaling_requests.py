"""Slurm creation policy shared by both cron entry points (Python 3.6)."""
import re


def dynamic_type(config, partition, name):
    matches = [item for queue in config if queue['name'] == partition
               for item in queue['instance_types'] if item['name'] == name]
    return len(matches) == 1 and matches[0].get('permanent') is False


# squeue %r can return Slurm's state description instead of the short code.
# Match the complete description before stripping comma-delimited node details.
NODE_UNAVAILABLE_DESCRIPTION = (
    'Nodes required for job are DOWN, DRAINED or reserved for jobs in higher priority partitions'
)


def constrained_type(queue, constraint):
    # slurm.conf advertises the type name and shape on each FUTURE node.
    types = queue['instance_types']
    default = next((item for item in types if item.get('default')), types[0])
    default = default['name'] if default.get('permanent') is False else None
    if constraint in ('', '(null)'):
        return default
    # Reject counts, brackets, empty terms and mixed operators whose Slurm
    # semantics cannot be inferred from one homogeneous node type.
    if not re.fullmatch(r'[A-Za-z0-9_.-]+(?:[&|][A-Za-z0-9_.-]+)*', constraint):
        return None
    if '&' in constraint and '|' in constraint:
        return None
    terms = set(re.split(r'[&|]', constraint))
    matches = []
    for item in types:
        if item.get('permanent') is not False:
            continue
        features = {item['name'], item.get('shape')}
        if (terms <= features or ('|' in constraint and terms & features)):
            matches.append(item['name'])
    if default in matches:
        return default
    return matches[0] if matches else None


def creationRequests(lines, config, include_constraint=False):
    requests = []
    for line in lines:
        fields = [value.strip() for value in line.split(';')]
        if len(fields) != 8:
            print('Skipping malformed squeue row: ' + repr(line))
            continue
        state, job, constraint, count, partition, user, dependency, reason = fields
        if state != 'PENDING' or dependency.lower() not in ('', '(null)', 'null', 'none'):
            continue
        # FUTURE nodes can produce ReqNodeNotAvail. Priority is also normal
        # for jobs behind the head of the queue during a cold start.
        if reason == NODE_UNAVAILABLE_DESCRIPTION:
            reason = 'ReqNodeNotAvail'
        if reason.split(',', 1)[0] not in ('Resources', 'ReqNodeNotAvail', 'Priority'):
            print('Skipping pending job {}: {}'.format(job, reason))
            continue
        queue = next((q for q in config if q['name'] == partition), None)
        if (not queue or not queue.get('instance_types') or not user or
                not re.fullmatch(r'[0-9]+(?:_[0-9]+|\+[0-9]+)?', job) or
                not re.fullmatch(r'[0-9]{1,10}', count) or int(count) < 1):
            print('Skipping invalid or unmanaged job {} in {}'.format(job, partition))
            continue
        instance = constrained_type(queue, constraint)
        if instance is None:
            print('Skipping pending job {}: unsupported constraint {}'.format(job, constraint))
            continue
        request = [int(count), instance, partition, job, user]
        if include_constraint:
            request.append(constraint)
        requests.append(request)
    return requests

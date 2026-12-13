"""Strict, credential-free daily snapshot schema; no runtime or hardware imports."""
from datetime import date
import json
import math
import re
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PROCESSING_VERSION = 'daily-aggregation-3.0'
PROVENANCE = {'operator_provided', 'synthetic', 'demonstration', 'unknown'}
METHODS = {'mask', 'hsv_area', 'bbox', 'bbox_fallback', 'unknown'}
REASONS = {'diameter_cm', 'quality', 'confidence', 'scale_conf', 'diameter_raw_cm', 'method'}
META_FIELDS = {'device_id', 'experiment_id', 'dataset_provenance', 'timezone', 'calibration_provenance'}
TOP_FIELDS = META_FIELDS | {'v', 'date', 'processing_version', 'source', 'batch_id',
                            'revision', 'full_snapshot', 'measurements', 'health', 'validation'}


def loads(text):
    """Reject duplicate JSON fields and nonstandard nonfinite constants."""
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('Duplicate JSON field')
            result[key] = value
        return result

    def invalid_constant(_value):
        raise ValueError('Nonfinite JSON constant')

    return json.loads(text, object_pairs_hook=pairs, parse_constant=invalid_constant)


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', value):
        raise ValueError('Identifier must be 1..128 safe ASCII characters, starting with a letter or digit')
    return value


def day(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
        raise ValueError('Date must be YYYY-MM-DD')
    try:
        date.fromisoformat(value)
    except ValueError:
        raise ValueError('Invalid calendar date') from None
    return value


def timezone(value):
    if not isinstance(value, str):
        raise ValueError('Timezone must be an IANA timezone name')
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError('Unknown timezone or unavailable system timezone data') from None
    return value


def fields(obj, expected):
    if not isinstance(obj, dict) or set(obj) != set(expected):
        raise ValueError('Missing or unsupported contract fields')


def integer(value, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError('Invalid integer count or identifier')


def number(value, minimum=0, maximum=None, positive=False):
    try:
        finite = type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        finite = False
    if (not finite
            or value < minimum or (positive and value <= 0)
            or (maximum is not None and value > maximum)):
        raise ValueError('Invalid finite numeric value')


def digest(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value):
        raise ValueError('Expected lowercase SHA256 digest')


def metadata(obj):
    fields(obj, META_FIELDS)
    identifier(obj['device_id'])
    identifier(obj['experiment_id'])
    if not isinstance(obj['dataset_provenance'], str) or obj['dataset_provenance'] not in PROVENANCE:
        raise ValueError('Invalid dataset provenance')
    timezone(obj['timezone'])
    calibration = obj['calibration_provenance']
    if calibration is not None:
        fields(calibration, {'kind', 'sha256'})
        if calibration['kind'] not in ('state_fingerprint', 'file_sha256'):
            raise ValueError('Invalid calibration provenance kind')
        digest(calibration['sha256'])


def validate_payload(payload):
    """Reject unversioned extensions, including authentication fields."""
    fields(payload, TOP_FIELDS)
    if type(payload['v']) is not int or payload['v'] != 3:
        raise ValueError('Expected schema version 3')
    metadata({key: payload[key] for key in META_FIELDS})
    day(payload['date'])
    identifier(payload['processing_version'])
    try:
        if str(UUID(payload['batch_id'])) != payload['batch_id']:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise ValueError('Invalid canonical batch UUID') from None
    integer(payload['revision'], 1)
    if payload['full_snapshot'] is not True:
        raise ValueError('Only complete daily snapshots are supported')
    fields(payload['source'], {'measurements_sha256', 'health_sha256'})
    for value in payload['source'].values():
        digest(value)
    if not isinstance(payload['measurements'], list):
        raise ValueError('Measurements must be an array')
    seen, valid_count = set(), 0
    for row in payload['measurements']:
        fields(row, {'fruit_id', 'diameter_cm', 'median_cm', 'mad_cm', 'valid_session_count',
                     'model_confidence', 'quality', 'scale_confidence', 'raw_bbox_cm',
                     'raw_bbox_count', 'method_counts'})
        integer(row['fruit_id'])
        if row['fruit_id'] in seen:
            raise ValueError('Duplicate fruit ID within snapshot')
        seen.add(row['fruit_id'])
        for key in ('diameter_cm', 'median_cm'):
            number(row[key], positive=True)
        number(row['mad_cm'])
        for key in ('model_confidence', 'quality', 'scale_confidence'):
            number(row[key], maximum=1)
        n = row['valid_session_count']
        integer(n, 1)
        integer(row['raw_bbox_count'])
        if row['raw_bbox_count'] > n:
            raise ValueError('Raw count exceeds valid sessions')
        if row['raw_bbox_count'] == n:
            number(row['raw_bbox_cm'], positive=True)
        elif row['raw_bbox_cm'] is not None:
            raise ValueError('Raw median requires the complete valid population')
        fields(row['method_counts'], METHODS)
        for count in row['method_counts'].values():
            integer(count)
        if sum(row['method_counts'].values()) != n:
            raise ValueError('Method counts do not equal valid session count')
        if n == 1 and (row['diameter_cm'] != row['median_cm'] or row['mad_cm'] != 0):
            raise ValueError('Inconsistent singleton summary')
        valid_count += n
    h = payload['health']
    fields(h, {'sessions', 'sessions_ok', 'markers_avg', 'oranges_avg', 'cpu_temp_avg',
               'disk_free_gb', 'errors', 'last_error', 'scale_flags'})
    for key in ('sessions', 'sessions_ok', 'errors'):
        integer(h[key])
    if h['sessions_ok'] + h['errors'] != h['sessions']:
        raise ValueError('Inconsistent health counts')
    for key in ('markers_avg', 'oranges_avg', 'cpu_temp_avg', 'disk_free_gb'):
        if h[key] is not None:
            number(h[key], minimum=-273.15 if key == 'cpu_temp_avg' else 0)
    for key, limit in (('last_error', 120), ('scale_flags', 200)):
        if not isinstance(h[key], str) or len(h[key]) > limit:
            raise ValueError('Invalid health text')
    checks = payload['validation']
    fields(checks, {'input_rows', 'valid_rows', 'rejected_rows', 'rejection_reasons', 'defaulted_fields'})
    for key in ('input_rows', 'valid_rows', 'rejected_rows'):
        integer(checks[key])
    if (checks['valid_rows'] != valid_count or
            checks['input_rows'] != checks['valid_rows'] + checks['rejected_rows']):
        raise ValueError('Inconsistent validation population')
    fields(checks['rejection_reasons'], REASONS)
    fields(checks['defaulted_fields'], {'confidence', 'quality', 'scale_conf'})
    for value in checks['rejection_reasons'].values():
        integer(value)
    if sum(checks['rejection_reasons'].values()) != checks['rejected_rows']:
        raise ValueError('Inconsistent rejection counts')
    for value in checks['defaulted_fields'].values():
        integer(value)
        if value > valid_count:
            raise ValueError('Inconsistent default count')
    return payload

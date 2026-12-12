"""One synthetic Session: fresh-instance restore, Runtime restart and reachable-head GC.

Admission uses the public fixture driver; k6 independently verifies committed tools
and artifact bytes. Only the already-owned fixture may be restarted or collected.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import re
from pathlib import Path
import sys
import time

discovery_root = str(Path(__file__).resolve().parents[1])
if discovery_root not in sys.path:
    sys.path.insert(0, discovery_root)
from runsc_acceptance.per_run import PerRunFixtureDriver, validate_cleanup

SOURCE = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('recovery_fixed_workload', SOURCE / 'perf/mock-model/fixed_workload.py')
workload = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workload)


ENCODINGS = ('tarZstdV1', 'directoryV1')


class RecoveryFixtureDriver(PerRunFixtureDriver):
    def restart(self):
        result = super().restart()
        code = """import json
from django.conf import settings
from app_core.models import Session
from app_core.workspace_snapshot_roots import request_workspace_snapshot_roots,WorkspaceRootsUnavailable
assert settings.DATABASES['default']['NAME']=='retained_acceptance'
assert Session.objects.count()==1
try:
 request_workspace_snapshot_roots(Session.objects.get(pk=SESSION_ID))
 ready=True
except WorkspaceRootsUnavailable:ready=False
print(json.dumps({'rootsReady':ready}))
""".replace('SESSION_ID', repr(self.sessions['workspace-recovery']))
        self.wait(lambda: self.sql(code), lambda value: value['rootsReady'], 'restarted Runtime recovery roots ready')
        return {**result, 'rootsReady': True}

    def settle(self, admitted):
        code = """import json
from django.conf import settings
from django.db import connection
assert settings.DATABASES['default']['NAME']=='retained_acceptance'
with connection.cursor() as cursor:
 cursor.execute('SELECT job_id,status,retry_count FROM runtime.runtime_jobs WHERE job_id=%s AND session_id=%s',
  ['agent_run.lifecycle:'+RUN_ID,SESSION_ID])
 row=cursor.fetchone()
 if row is None:raise RuntimeError('original canonical Job missing')
 print(json.dumps(dict(zip(['jobId','status','retryCount'],row))))
""".replace('RUN_ID', repr(admitted['agentRunId'])).replace('SESSION_ID', repr(admitted['sessionId']))
        def observe():
            value = self.sql(code)
            if value['retryCount'] != 0 or value['status'] not in ('queued', 'leased', 'running', 'succeeded'):
                raise RuntimeError('normal recovery gate consumed failure budget or lost canonical Job')
            return value
        return self.wait(observe, lambda value: value['status'] == 'succeeded', 'original canonical Job settled')

    def head(self, session_id):
        code = """import hashlib,io,json
from django.conf import settings
from django.core.files.storage import default_storage
from django.db import transaction
from app_core.models import Session,WorkspaceSnapshotObject
from app_core.workspace_directory import pin_directory,_read_manifest
from app_core.workspace_snapshot import validate_snapshot_stream
assert settings.DATABASES['default']['NAME']=='retained_acceptance'
with transaction.atomic():
 session=Session.objects.get(pk=SESSION_ID,workspace_id=WORKSPACE_ID)
 value={'baselineKnown':session.workspaceBaselineKnown,'generation':session.workspaceGeneration,
  'storageKey':session.workspaceStorageKey,'snapshotSha256':session.workspaceSnapshotSha256,
  'snapshotEncoding':session.workspaceSnapshotEncoding,'snapshotSizeBytes':session.workspaceSnapshotSizeBytes,
  'expandedSizeBytes':session.workspaceExpandedSizeBytes,'fileCount':session.workspaceFileCount}
 if value['baselineKnown'] is not True or value['generation']<1:raise RuntimeError('known committed nonempty head required')
 expected=f"workspaces/{session.workspace_id}/sessions/{session.pk}/snapshots/{value['generation']}/{value['snapshotSha256'][7:]}.snapshot"
 if value['storageKey']!=expected or not 0<value['snapshotSizeBytes']<=8*1024**2:raise RuntimeError('bounded canonical head required')
 if not WorkspaceSnapshotObject.objects.filter(session=session,storageKey=expected,kind='snapshot',state='live',registered=True,
                                                snapshotEncoding=value['snapshotEncoding']).exists():
  raise RuntimeError('exact live head registration required')
 with default_storage.open(expected,'rb') as stream:data=stream.read(8*1024**2+1)
 if len(data)!=value['snapshotSizeBytes']:raise RuntimeError('actual head size mismatch')
 value['payloadSha256']='sha256:'+hashlib.sha256(data).hexdigest()
 if value['payloadSha256']!=value['snapshotSha256']:raise RuntimeError('actual head digest mismatch')
 descriptor={key:value[key] for key in ('snapshotSha256','snapshotSizeBytes','expandedSizeBytes','fileCount')}
 if value['snapshotEncoding']=='tarZstdV1':
  manifest=validate_snapshot_stream(io.BytesIO(data),descriptor|{'encoding':'tarZstdV1'})
 elif value['snapshotEncoding']=='directoryV1':
  with pin_directory(data,descriptor) as (tree,_):
   manifest=json.loads(_read_manifest(tree,descriptor))
  value['directoryReceipt']=json.loads(data)
 else:
  raise RuntimeError('unsupported encoding for a new nonempty head')
 tree={key:manifest[key] for key in ('files','directories','symlinks')}
 if sum(len(nodes) for nodes in tree.values())!=value['fileCount']:
  raise RuntimeError('actual head node count mismatch')
 if sum(file['sizeBytes'] for file in tree['files'])!=value['expandedSizeBytes']:
  raise RuntimeError('actual head expanded size mismatch')
 value['tree']=tree
 value['treeSha256']='sha256:'+hashlib.sha256(json.dumps(tree,sort_keys=True,separators=(',',':')).encode()).hexdigest()
 print(json.dumps(value))
""".replace('SESSION_ID', repr(session_id)).replace('WORKSPACE_ID', repr(self.seed['workspaceId']))
        return self.sql(code)

    def publication_requests(self):
        raw = self.dc('logs', '--no-color', '--no-log-prefix', 'api')
        return [{'operation': operation, 'status': int(status)} for operation, status in re.findall(
            r'"POST /internal/agent-runs/session-workspace/(commit|preserve) HTTP/[0-9.]+" ([0-9]{3})', raw)]

    def preservation(self, admitted):
        code = """import json
from django.conf import settings
from app_core.models import SessionWorkspacePreservation
assert settings.DATABASES['default']['NAME']=='retained_acceptance'
receipts=list(SessionWorkspacePreservation.objects.filter(session_id=SESSION_ID,agent_run_id=RUN_ID).values(
 'id','origin_agent_run_id','instance_id','container_id','baseline','workspace','snapshot_encoding','storage_key')[:2])
if len(receipts)>1:raise RuntimeError('multiple stopped-preservation receipts for one execution')
print(json.dumps({'receipt':receipts[0] if receipts else None}))
""".replace('SESSION_ID', repr(admitted['sessionId'])).replace('RUN_ID', repr(admitted['agentRunId']))
        return self.sql(code)['receipt']

    def collect(self, old, current):
        # Real grace/cutoff, with no timestamp rewrites or fabricated garbage.
        time.sleep(2)
        code = """import json
import os
from datetime import timedelta
from pathlib import Path
from django.conf import settings
from django.core.files.storage import default_storage
from django.utils import timezone
from app_core.models import Session,WorkspaceSnapshotObject
from app_core.workspace_snapshot_gc import collect_workspace_snapshot_gc
assert settings.DATABASES['default']['NAME']=='retained_acceptance'
session=Session.objects.get()
old,current=OLD_KEY,CURRENT_KEY
receipts=RECEIPTS
def state(key,receipt):
 row=WorkspaceSnapshotObject.objects.get(storageKey=key,session=session)
 directory=None if receipt is None else (Path(os.environ['CENTAERIS_WORKSPACE_DIRECTORY_ROOT'])/receipt['pool']/receipt['version']).exists()
 return {'objectState':row.state,'stored':default_storage.exists(key),'directoryPresent':directory}
before=[state(old,receipts[0]),state(current,receipts[1])]
if any(row['objectState']!='live' or not row['stored'] or row['directoryPresent'] is False for row in before):
 raise RuntimeError('expected both distinct live versions before collection')
cutoff=timezone.now()-timedelta(seconds=1)
planned=collect_workspace_snapshot_gc(cutoff,True)
if planned.failures or old not in planned.planned or current in planned.planned:
 raise RuntimeError('old head must be eligible and the current head protected')
actual=collect_workspace_snapshot_gc(cutoff,False)
after=[state(old,receipts[0]),state(current,receipts[1])]
if (actual.failures or old not in actual.cleaned or current in actual.cleaned
    or after[0]!={'objectState':'collected','stored':False,'directoryPresent':False if receipts[0] else None}
    or after[1]!=before[1]):
 raise RuntimeError('actual old-head collection/current-head preservation failed')
print(json.dumps({'planned':planned.planned,'cleaned':actual.cleaned,'blocked':actual.blocked,'preserved':current,
                  'before':before,'after':after}))
""".replace('OLD_KEY', repr(old['storageKey'])).replace('CURRENT_KEY', repr(current['storageKey'])).replace(
            'RECEIPTS', repr([version.get('directoryReceipt') for version in (old, current)]))
        return self.sql(code)


def verify_run(driver, admitted, sample, binary):
    """Run the existing smoke verifier against this exact public admission."""
    phase = sample['phase']
    fixture = {'schema': 'workspace.perf.run.observation.v1', **{key: admitted[key] for key in ('sessionId', 'agentRunId')},
               'expectedCommandSha256': 'sha256:' + hashlib.sha256(workload.recovery_command(sample).encode()).hexdigest(),
               'expectedArtifact': workload.recovery_expectation(sample['caseId'])}
    path = driver.result / (phase + '-observation.json')
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        json.dump(fixture, stream)
    environment = {key: value for key, value in driver.environment.items()
                   if key.upper() in {'PATH', 'HOME', 'TMP', 'TMPDIR', 'TEMP', 'SYSTEMROOT'}}
    environment.update(API_BASE=driver.base, PERF_WORKSPACE_ID=driver.seed['workspaceId'],
                       PERF_MODEL_REFS=json.dumps({'short': driver.seed['modelConfigRef']}),
                       PERF_ADMIN_EMAIL=driver.seed['email'], PERF_ADMIN_PASSWORD=driver.seed['password'],
                       PERF_RUN_FIXTURE_PATH=str(path), K6_NO_USAGE_REPORT='true')
    # Only the allowlisted success record becomes evidence; process diagnostics remain private.
    import subprocess
    result = subprocess.run([str(binary), '--log-format', 'json', 'run', '--summary-export',
                             str(driver.result / (phase + '-k6-summary.json')),
                             str(SOURCE / 'perf/k6/scenarios/run-smoke.js')], env=environment,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180)
    if result.returncode != 0:
        raise RuntimeError('k6 recovery phase failed: ' + phase)
    records = []
    for line in result.stdout.splitlines() + result.stderr.splitlines():
        try:
            message = json.loads(line).get('msg', '')
        except (ValueError, AttributeError):
            continue
        if message.startswith('PERF_RECOVERY_RUN '):
            records.append(json.loads(message[len('PERF_RECOVERY_RUN '):]))
    if len(records) != 1:
        raise RuntimeError('one independently verified k6 artifact required')
    record = records[0]
    if (record.get('schema') != 'workspace.perf.run.verified.v1'
            or any(record.get(key) != admitted[key] for key in ('sessionId', 'agentRunId'))
            or any(record.get('artifact', {}).get(key) != value for key, value in fixture['expectedArtifact'].items() if key != 'filename')):
        raise RuntimeError('k6 verification identity or byte evidence mismatch')
    return record


def _known_head(head, encoding, sample):
    if (head.get('baselineKnown') is not True or type(head.get('generation')) is not int or head['generation'] < 1
            or not head.get('storageKey') or head.get('snapshotEncoding') != encoding
            or any(type(head.get(key)) is not int or head[key] < 1 for key in ('snapshotSizeBytes', 'expandedSizeBytes', 'fileCount'))
            or not re.fullmatch(r'sha256:[0-9a-f]{64}', head.get('snapshotSha256', ''))
            or head.get('payloadSha256') != head.get('snapshotSha256')
            or not re.fullmatch(r'sha256:[0-9a-f]{64}', head.get('treeSha256', ''))
            or ('directoryReceipt' in head) != (encoding == 'directoryV1')):
        raise RuntimeError('known durable nonempty verified Session head required')
    expected = workload.recovery_tree(sample)
    tree = head['tree']
    files = {file['path']: file for file in tree['files']}
    if (any(files.get(file['path']) != file for file in expected['files'])
            or any(directory not in tree['directories'] for directory in expected['directories'])
            or any(link not in tree['symlinks'] for link in expected['symlinks'])):
        raise RuntimeError('committed workspace differs from the expected recovery tree')


def _verify_read_only_publication(head, restored, admitted, proof, receipt, requests):
    if head['tree'] != restored['tree']:
        raise RuntimeError('read-only restore changed workspace content or portable metadata')
    if head == restored:
        return 'unchangedHead'
    if head['generation'] != restored['generation'] + 1 or head['storageKey'] == restored['storageKey']:
        raise RuntimeError('read-only publication did not advance exactly one generation')
    descriptor = ('generation', 'snapshotSha256', 'snapshotSizeBytes', 'expandedSizeBytes', 'fileCount')
    if (not receipt or not receipt.get('id') or receipt['origin_agent_run_id'] != admitted['agentRunId']
            or receipt['instance_id'] != proof['instanceId'] or receipt['container_id'] != proof['containerId']
            or receipt['snapshot_encoding'] != head['snapshotEncoding'] or receipt['storage_key'] != head['storageKey']
            or any(receipt['baseline'].get(key) != restored[key] or receipt['workspace'].get(key) != head[key]
                   for key in descriptor)):
        raise RuntimeError('read-only advance lacks the exact stopped-instance preservation receipt')
    commits = [request for request in requests if request == {'operation': 'commit', 'status': 201}]
    preservations = [request for request in requests if request == {'operation': 'preserve', 'status': 200}]
    if (len(commits) > 1 or not preservations
            or (commits and requests.index(commits[0]) > requests.index(preservations[0]))):
        raise RuntimeError('read-only advance lacks authoritative publication requests')
    return 'terminalCommit' if commits else 'stoppedPreservation'


def run(fixture, result, binary, *, expected_encoding='tarZstdV1', dependencies=None):
    if expected_encoding not in ENCODINGS:
        raise ValueError('current recovery encoding required')
    dependencies = dependencies or {'driver': RecoveryFixtureDriver, 'verify': verify_run}
    fixture, result = Path(fixture), Path(result)
    manifest = json.loads((fixture / 'manifest.json').read_text()) if (fixture / 'manifest.json').exists() else {}
    driver = dependencies['driver'](fixture, result,
                                    expected_running_limit=manifest.get('sharedWorkload', {}).get('environmentCount', 2))
    if driver.manifest.get('workspaceRecovery') is not True or driver.manifest.get('executionMode') != 'perRun':
        raise RuntimeError('explicit isolated perRun workspace recovery fixture required')
    report = {'schema': 'runsc.workspace.recovery.acceptance.v1', 'status': 'failedPreserved',
              'sourceRevision': driver.manifest['sourceRevision'], 'caseId': driver.tag,
              'expectedEncoding': expected_encoding,
              'runs': [], 'cleanup': [], 'heads': [], 'verifiedArtifacts': [], 'canonicalJobs': [],
              'publicationRequests': [], 'preservations': []}
    session = None
    instances, containers = set(), set()
    try:
        for phase in ('write', 'readAndAdvance', 'read'):
            report['lastPhase'] = phase
            sample = {'schema': 'workspace.recovery.fixture.v1', 'caseId': driver.tag, 'phase': phase}
            prior_requests = driver.publication_requests()
            admitted = driver.admit('workspace-recovery', workload.RECOVERY_MARKER + json.dumps(sample))
            if session is not None and admitted['sessionId'] != session:
                raise RuntimeError('same original public Session required')
            session = admitted['sessionId']
            report['verifiedArtifacts'].append(dependencies['verify'](driver, admitted, sample, binary))
            row = driver.completed(admitted)
            proof = driver.per_run_cleanup(admitted)
            try:
                validate_cleanup([proof], [row])
            except ValueError as error:
                raise RuntimeError('original Run cleanup evidence rejected') from error
            if (row['instanceId'] != proof['instanceId'] or row['instanceId'] in instances
                    or proof['containerId'] in containers or not driver.per_run_inventory_absent()):
                raise RuntimeError('fresh physical instance and exact absence between Runs required')
            instances.add(row['instanceId'])
            containers.add(proof['containerId'])
            report['runs'].append(row)
            report['cleanup'].append(proof)
            report['canonicalJobs'].append(driver.settle(admitted))
            requests = driver.publication_requests()
            if requests[:len(prior_requests)] != prior_requests:
                raise RuntimeError('API publication requests changed across one execution')
            requests = requests[len(prior_requests):]
            report['publicationRequests'].append(requests)
            receipt = driver.preservation(admitted)
            report['preservations'].append(receipt)
            head = driver.head(session)
            report['heads'].append(head)
            _known_head(head, expected_encoding, sample)
            if phase == 'readAndAdvance':
                old = report['heads'][0]
                if head['generation'] <= old['generation'] or head['storageKey'] == old['storageKey']:
                    raise RuntimeError('independent churn must advance committed head before GC')
                report['restart'] = driver.restart()
                if (report['restart'].get('performed') is not True
                        or report['restart'].get('beforeRuntimeStartedAt') == report['restart'].get('afterRuntimeStartedAt')
                        or driver.head(session) != head):
                    raise RuntimeError('committed head changed across owned Runtime restart')
                report['gc'] = driver.collect(old, head)
                if driver.head(session) != head:
                    raise RuntimeError('GC changed committed head')
            elif phase == 'read':
                restored = report['heads'][1]
                report['readOnlyComparison'] = {
                    'generationBefore': restored['generation'],
                    'generationAfter': head['generation'],
                    'storedPayloadEqual': head['snapshotSha256'] == restored['snapshotSha256'],
                    'treeEqual': head['tree'] == restored['tree'],
                }
                report['readOnlyComparison']['publisher'] = _verify_read_only_publication(
                    head, restored, admitted, proof, receipt, requests)
        report.update(status='passed', sessionId=session, responsibility='released')
        return report
    except BaseException as error:
        report['errorType'] = type(error).__name__
        raise
    finally:
        (result / 'workspace-recovery-report.json').write_text(json.dumps(report, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixture', type=Path, required=True)
    parser.add_argument('--result', type=Path, required=True)
    parser.add_argument('--k6-binary', type=Path, required=True)
    parser.add_argument('--encoding', choices=ENCODINGS, default='tarZstdV1')
    args = parser.parse_args()
    binary = args.k6_binary.resolve(strict=True)
    with binary.open('rb') as stream:
        if stream.read(6) != b'\x7fELF\x02\x01':
            parser.error('pinned Linux ELF64 k6 required')
    report = run(args.fixture, args.result, binary, expected_encoding=args.encoding)
    print(json.dumps({'status': report['status'], 'completedRuns': len(report['runs']), 'sessionId': report['sessionId']}))


if __name__ == '__main__':
    main()

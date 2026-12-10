"""Validate actual authoritative tool events, independently of model intent."""
def command_facts(records, marker, expected):
    calls=[]
    results={}
    for event in records:
        body=event.payload
        payload=body.get('payload',{})
        if body.get('type')=='tool_call' and payload.get('toolName')=='bash':
            command=payload.get('normalizedInput',{}).get('command','')
            if marker in command:
                calls.append(payload)
        if body.get('type')=='tool_result':
            results.setdefault(payload.get('callId'),[]).append(payload)
    ids=[call.get('callId') for call in calls]
    if len(calls)!=expected or len(set(ids))!=expected or None in ids:
        raise RuntimeError('workload lacks exact distinct authoritative command calls')
    for index,call in enumerate(calls):
        token=marker+('%04d'%index if marker=='acceptance-long-' else '')
        expected_command='printf '+token
        if marker=='acceptance-long-':
            expected_command="printf '%%s\\n' %04d >> /mnt/data/retained-long-run-markers.txt; printf acceptance-long-%04d" % (index,index)
        matched=results.get(call['callId'],[])
        if (call.get('normalizedInput',{}).get('command')!=expected_command
                or len(matched)!=1 or matched[0].get('resultState')!='successWithOutput'
                or token not in matched[0].get('modelContent','')):
            raise RuntimeError('workload lacks a unique successful actual result for each command')
    return {'attemptedCommands':len(calls),'completedCommands':len(calls),'distinctCallIds':len(set(ids))}


def instructions_facts(lines, expected_digest):
    import json
    observations=[]
    for line in lines:
        try:row=json.loads(line)
        except (ValueError,TypeError):continue
        if isinstance(row,dict) and row.get('kind')=='automaticInstructionsObserved':
            index=row.get('commandIndex')
            if (type(index) is not int or not 0<=index<1000
                    or row.get('instructionSha256')!=expected_digest):
                raise RuntimeError('model request instructions observation has wrong identity')
            observations.append(row)
    if {row['commandIndex'] for row in observations}!=set(range(1000)):
        raise RuntimeError('automatic AGENTS.md instructions were not observed for all long-work requests')
    return {'observations':len(observations),'distinctCommandIndices':1000,'instructionSha256':expected_digest}


def read_observation_rows(cursor, session_id, last_sequence):
    cursor.execute(
        "SELECT sequence,payload::text FROM public.app_core_sessionevent "
        "WHERE session_id=%s AND sequence<=%s AND payload->>'type' IN ('model_request_started','compaction') "
        "ORDER BY sequence LIMIT 15001", [session_id,last_sequence])
    return cursor.fetchall()


def observation_views(rows, decode):
    import hashlib,json
    if len(rows)>15000 or sum(len(raw.encode()) for _,raw in rows)>64*1024*1024:
        raise RuntimeError('ordered observation bound exceeded')
    base=None
    latest_main=None
    active=[]
    previous_sequence=0
    for sequence,raw in rows:
        if type(sequence) is not int or sequence<=previous_sequence:
            raise RuntimeError('observation sequence is out of order')
        previous_sequence=sequence
        wire=decode(json.loads(raw))
        if wire['type']=='compaction':
            base=None
            latest_main=None
            active=[]
            continue
        body=wire['payload']
        stored=body.get('observations')
        if not isinstance(stored,dict) or set(stored)!={
                'baseSequence','previousSequence','observationCount','changes','observationDigest','dispatchMessageDigest'}:
            raise RuntimeError('stored observation record is invalid')
        anchor,count,changes=stored['baseSequence'],stored['observationCount'],stored['changes']
        if (type(anchor) is not int or not 0<anchor<=sequence or type(count) is not int
                or count<0 or not isinstance(changes,str)):
            raise RuntimeError('stored observation fields are invalid')
        previous=stored['previousSequence']
        preimage=json.dumps([wire.get('sessionId'),wire.get('agentRunId'),wire.get('eventId'),
            body.get('purpose'),sequence,anchor,previous,count,changes,stored['dispatchMessageDigest']],
            ensure_ascii=False,separators=(',',':')).encode()
        actual='sha256:'+hashlib.sha256(b'centaeris.model_observation_record.v1\0'+preimage).hexdigest()
        if actual!=stored['observationDigest']:
            raise RuntimeError('observation digest mismatch')
        standalone=body.get('purpose')=='compaction'
        if anchor==sequence:
            if previous is not None or (not standalone and base is not None):
                raise RuntimeError('unexpected ordered observation base')
            view=[]
        elif not standalone and anchor==base and type(previous) is int and previous==latest_main:
            view=active
        else:
            raise RuntimeError('ordered observation base missing')
        changed=[]
        last=-1
        length=min(len(view),count)
        for index,value in json.loads(changes):
            if (type(index) is not int or not last<index<count
                    or index>length):
                raise RuntimeError('ordered observation positions are invalid')
            if type(value) is int:
                if not 0<=value<len(view):raise RuntimeError('ordered observation move is invalid')
                value=view[value]
            if not isinstance(value,dict):raise RuntimeError('stored observation is invalid')
            changed.append((index,value))
            length+=index==length
            last=index
        del view[count:]
        for index,value in changed:
            if index==len(view):view.append(value)
            else:view[index]=value
        if len(view)!=count:raise RuntimeError('ordered observation view is incomplete')
        if not standalone:
            base,latest_main,active=anchor,sequence,view
        yield sequence,stored['observationDigest'],view


def agents_observation_facts(records, rows, instructions, decode=lambda value:value):
    import hashlib
    main={event.sequence for event in records if event.payload.get('type')=='model_request_started'
        and event.payload['payload'].get('purpose')=='main'}
    if len(main)<1000:raise RuntimeError('long Run lacks enough actual main requests')
    wanted='# AGENTS.md instructions for /mnt/data\n\n<INSTRUCTIONS>\n'+instructions+'\n</INSTRUCTIONS>'
    digests=set()
    seen=set()
    for sequence,key,view in observation_views(rows,decode):
        if sequence not in main:continue
        if not any(value.get('message',{}).get('messageId','').endswith(':agents_context')
            and value['message'].get('role')=='user' and value['message'].get('content')==wanted
            for value in view if value.get('kind')=='message'):
            raise RuntimeError('main request lacks exact authoritative AGENTS.md content')
        seen.add(sequence)
        digests.add(key)
    if seen!=main:raise RuntimeError('main request observation is missing')
    return {'mainRequestsWithAgentsInstructions':len(seen),
        'agentsFileSha256':hashlib.sha256(instructions.encode()).hexdigest(),
        'observationRecordDigests':len(digests)}

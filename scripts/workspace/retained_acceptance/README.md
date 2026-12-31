# Historical workload evidence

This directory retains the offline checks for command records, instructions
and ordered model observations. Run them from the repository root.

~~~sh
python3 -B -m unittest discover -s scripts/workspace/retained_acceptance -p 'test_*.py'
~~~

The checks reject duplicate calls, incomplete or incorrect results, missing
request records and unexpected instructions in model input. They use local
test data. See the [archived fixture](https://github.com/EchoTrigger/centaeris/blob/c306564ab97a3f02417230ab156855dc10220f73/scripts/workspace/retained_acceptance/README.md)
to interpret older deployment records.

For current deployment checks, follow the [Workspace release gate](../../../docs/workspace/eval/ReleaseGate.md).

"""Read CEL's checked program using the upstream cel.expr descriptors."""
from importlib.resources import files

from google.protobuf import (
    descriptor_pb2, descriptor_pool, duration_pb2, empty_pb2, json_format, message_factory, struct_pb2, timestamp_pb2,
)


def _checked_expr():
    pool = descriptor_pool.DescriptorPool()
    for module in (duration_pb2, empty_pb2, struct_pb2, timestamp_pb2):
        pool.AddSerializedFile(module.DESCRIPTOR.serialized_pb)
    source = files(__package__).joinpath("third_party/cel/checked.json").read_text(encoding="utf-8")
    for descriptor in json_format.Parse(source, descriptor_pb2.FileDescriptorSet()).file:
        pool.Add(descriptor)
    return message_factory.GetMessageClass(pool.FindMessageTypeByName("cel.expr.CheckedExpr"))


CheckedExpr = _checked_expr()

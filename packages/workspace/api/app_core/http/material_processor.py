"""Internal capability check for the isolated document processor."""
from django.http import JsonResponse
from ninja import Router

from app_core.models import MaterialProcessor
from .json_body import decode_json_object
from .security import internal_token_auth

router = Router(tags=["internal"], by_alias=True)


@router.post("/materials/processor", auth=internal_token_auth, response=None, include_in_schema=False)
def material_processor_specification(request):
    try:
        if decode_json_object(request) != {"schema": "workspace.material.processor.v1"}:
            raise ValueError
        processor = MaterialProcessor.objects.select_related("specification").get(name="document")
        return JsonResponse({
            "schema": "workspace.material.processor.result.v1",
            "processingSpecification": processor.specification.payload,
            "specDigest": processor.specification_id,
        }, headers={"Cache-Control": "no-store"})
    except ValueError:
        return JsonResponse({"error": "material_processor_request_invalid"}, status=400)
    except MaterialProcessor.DoesNotExist:
        return JsonResponse({"error": "material_processor_unavailable"}, status=503)

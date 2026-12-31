"""Verify the images used by both workers match their Compose builds."""
import json
import subprocess
import sys


def inspect_image(reference):
    output = subprocess.run(
        ["docker", "image", "inspect", reference], capture_output=True, text=True, check=True,
    )
    return json.loads(output.stdout)[0]


def verify_images(config, inspect=inspect_image):
    services = config["services"]
    material = services["material-worker"]["environment"]
    processor = inspect(services["document-processor"]["image"])
    if processor["Id"] != inspect(material["MATERIAL_PROCESSOR_IMAGE"])["Id"]:
        raise ValueError("material-worker references a different image than the document processor build")
    environment = dict(item.split("=", 1) for item in processor["Config"]["Env"])
    if environment.get("CENTAERIS_PROCESSOR_DEVICE") != material["MATERIAL_PROCESSOR_DEVICE"]:
        raise ValueError("document-processor: built device differs from worker device")
    if inspect(services["api"]["image"])["Id"] != inspect(services["chat-worker"]["image"])["Id"]:
        raise ValueError("chat-worker references a different image than the API build")


if __name__ == "__main__":
    verify_images(json.load(sys.stdin))
    print("Worker image identities and processor device match the Compose build.")

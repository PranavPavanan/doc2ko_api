import boto3
from botocore.config import Config
from langchain_aws import ChatBedrockConverse
from .base import get_secret_from_vault

def create_llm(model_name, config, account = None, vault_token=None, vault_url=None):
    VPCendpoint = config.get("Endpointurl", "endpoint_url", fallback="").strip() or None
    region = config.get("Bedrockregion", "region", fallback="us-east-1").strip()
    guardrail_id = config.get("Guardrails", "id", fallback="").strip() or None
    guardrail_version = config.get("Guardrails", "version", fallback="").strip() or None
    model_id = model_name or config.get("Model", "model_id", fallback="").strip()

    auth_mode = config.get("AWSAuth", "mode", fallback="iam").lower()

    client_kwargs = {
        "service_name": "bedrock-runtime",
        "region_name": region,
        "config": Config(read_timeout=1000),
    }

    if auth_mode == "keyvault":
        aws_key_name = config.get("KeyVault", "aws_access_key", fallback="aws-ikon-access-key")
        creds = get_secret_from_vault(aws_key_name, vault_token, vault_url)
        client_kwargs.update({
            "aws_access_key_id": creds.get("aws_access_key_id"),
            "aws_secret_access_key": creds.get("aws_secret_access_key"),
            "aws_session_token": creds.get("aws_session_token"),
        })
    elif auth_mode == "direct":
        aws_key = config.get("AWSCredentials", "aws_access_key_id", fallback="").strip()
        aws_secret = config.get("AWSCredentials", "aws_secret_access_key", fallback="").strip()
        
        if not aws_key or not aws_secret:
            raise ValueError(
                "AWS credentials are not configured. "
                "Please configure your AWS credentials in the GUI or config file, "
                "or set auth_mode to 'iam' to use IAM role."
            )
        
        client_kwargs.update({
            "aws_access_key_id": aws_key,
            "aws_secret_access_key": aws_secret,
            "aws_session_token": config.get("AWSCredentials", "aws_session_token", fallback="").strip() or None,
        })
    
    # Validate model_id is configured
    if not model_id:
        raise ValueError("AWS Bedrock Model ID is not configured.")

    if VPCendpoint:
        client_kwargs["endpoint_url"] = VPCendpoint

    kwargs = {
        "model_id": model_id,
        "client": boto3.client(**client_kwargs),
        "request_metadata": {"tenant_name": account},
        "provider": "anthropic",
        "region_name": region,
    }

    if guardrail_id and guardrail_version:
        kwargs["guardrail_config"] = {
            "guardrailIdentifier": guardrail_id,
            "guardrailVersion": guardrail_version,
            "trace": "enabled",
        }

    return ChatBedrockConverse(**kwargs)

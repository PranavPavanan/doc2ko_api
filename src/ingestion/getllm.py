import os
import boto3
import base64
import requests
from botocore.config import Config
from langchain_openai import AzureChatOpenAI
from langchain_aws import ChatBedrockConverse


class ModelNotFoundException(Exception):
    pass


# ===================  Helper to fetch secret from KeyVault API  =================

def get_secret_from_vault(user_key: str, token: str, vault_url: str):
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}"
    }
    response = requests.get(f"{vault_url}key={user_key}", headers=headers)
    response.raise_for_status()
    return response.json()['secret']


# ===================  Bedrock Credentials  =================

def AWS_bedrock_llm(model_name, config, account, vault_token=None, vault_url=None):
    VPCendpoint = config.get("Endpointurl", "endpoint_url", fallback="").strip() or None
    region = config.get("Bedrockregion", "region", fallback="us-east-1").strip()
    guardrail_id = config.get("Guardrails", "id", fallback="").strip() or None
    guardrail_version = config.get("Guardrails", "version", fallback="").strip() or None
    model_id = config.get("Model", "model_id", fallback="").strip()

    auth_mode = config.get("AWSAuth", "mode", fallback="iam").lower()

    client_kwargs = {
        "service_name": "bedrock-runtime",
        "region_name": region,
        "config": Config(read_timeout=1000),
    }
    
    if auth_mode == "keyvault":
        # one vault call returns all AWS creds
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


# ===================  Azure Credentials  =================

def Azure_OpenAI_llm(model_name, config, vault_token=None, vault_url=None):
    auth_mode = config.get("AzureAuth", "mode").lower()

    if auth_mode == "keyvault":
        azure_key_name = config.get("KeyVault", "azure_user_key", fallback="azure-openai-ikon-apikey")
        creds = get_secret_from_vault(azure_key_name, vault_token, vault_url)
        apiKey = creds.get("password")
    else:
        apiKey = config.get("AzureCredentials", "apiKey", fallback="").strip()
        if not apiKey:
            raise ValueError(
                "Azure OpenAI API Key is not configured. "
                "Please configure your Azure credentials in the GUI or config file."
            )
        # Azure portal provides base64-encoded keys, decode them
        apiKey = base64.b64decode(apiKey).decode("utf-8")

    
    EndPoint = config.get("AzureCredentials", "Endpoint", fallback="").strip()
    Deployment = config.get("AzureCredentials", "Deployment", fallback="").strip()
    Version = config.get("AzureCredentials", "version", fallback="2024-12-01-preview").strip()
    
    # Validate required fields
    if not EndPoint:
        raise ValueError("Azure OpenAI Endpoint is not configured.")
    if not Deployment:
        raise ValueError("Azure OpenAI Deployment is not configured.")

    os.environ["AZURE_OPENAI_ENDPOINT"] = EndPoint
    os.environ["OPENAI_API_KEY"] = apiKey
    os.environ["OPENAI_API_TYPE"] = "azure"
    os.environ["OPENAI_API_VERSION"] = Version
    os.environ["azure_endpoint"] = EndPoint

    return AzureChatOpenAI(
        temperature=0.6,
        azure_endpoint=EndPoint,
        api_key=apiKey,
        deployment_name=Deployment,
        api_version=Version
    )


# ===================  Dispatcher  =================

def get_llm_provider(model_name, config, tenant_name="Default"):
    vault_token = config.get("KeyVault", "vault_token", fallback=None)
    vault_url = config.get("KeyVault", "vault_url", fallback="http://127.0.0.1:5010/secrets?")

    if model_name == "aws":
        return AWS_bedrock_llm(model_name, config, tenant_name, vault_token, vault_url)
    elif model_name == "azureai":
        return Azure_OpenAI_llm(model_name, config, vault_token, vault_url)
    else:
        raise ModelNotFoundException(f"No Such Model with name '{model_name}'")

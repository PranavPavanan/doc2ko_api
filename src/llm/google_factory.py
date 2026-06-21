"""
Google Gemini LLM Factory

NOTE: This module is currently COMMENTED OUT for future development.
The Google Gemini provider integration is not currently active in the GUI.
This code is preserved for future implementation.
"""

# ============================================================================
# FUTURE DEVELOPMENT - Google Gemini Provider (Currently Inactive)
# ============================================================================

import os
from langchain_google_genai import ChatGoogleGenerativeAI
from .base import get_secret_from_vault

def create_llm(model_name, config, account=None, vault_token=None, vault_url=None):
    """
    Create Google Gemini LLM instance
    
    Args:
        model_name: Model name (not used, defaults to gemini-2.5-flash)
        config: Configuration parser object
        account: Account identifier (not used for Google)
        vault_token: Vault token for secret retrieval
        vault_url: Vault URL for secret retrieval
    
    Returns:
        ChatGoogleGenerativeAI instance
    """
    # Get API key from config
    api_key = config.get("google", "api_key", fallback="").strip()
    
    if not api_key:
        raise ValueError(
            "Google Gemini API Key is not configured. "
            "Please configure your Google API key in the GUI or config file."
        )
    
    # Use gemini-2.5-flash as the default model (stable and fast)
    model = model_name or "gemini-2.5-flash"
    
    # Set environment variable for Google API
    os.environ["GOOGLE_API_KEY"] = api_key
    
    # Create and return ChatGoogleGenerativeAI instance
    return ChatGoogleGenerativeAI(
        model=model,
        google_api_key=api_key,
        temperature=0.6,
        convert_system_message_to_human=True  # Gemini doesn't support system messages natively
    )

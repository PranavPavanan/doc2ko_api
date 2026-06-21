import requests

class ModelNotFoundException(Exception):
    pass

def get_secret_from_vault(user_key: str, token: str, vault_url: str):
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}"
    }
    response = requests.get(f"{vault_url}key={user_key}", headers=headers)
    response.raise_for_status()
    return response.json()['secret']

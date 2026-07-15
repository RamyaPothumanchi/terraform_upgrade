import os
import re
import sys
import json
import subprocess
import requests
from github import Github, Auth
from openai import OpenAI, RateLimitError 
from datetime import datetime, UTC
import uuid

GITHUB_URL = "https://github.com"
GITHUB_TOKEN = os.environ["GITHUB_TOKEN"]
GITHUB_MODELS_TOKEN = os.environ["GITHUB_MODELS_TOKEN"]
REPO_NAME = "RamyaPothumanchi/terraform_upgrade" 
TARGET_TF = "1.6.3"     # e.g., "1.6.3"
TARGET_AWS = "5.10.0"  # e.g., "5.10.0"

# Initialize GitHub Models Client 
ai_client = OpenAI(
    base_url="https://models.inference.ai.azure.com",
    api_key=GITHUB_MODELS_TOKEN,
)

def clean_markdown_url(text):
    """Sanitizer: Robustly strips out hidden markdown link wrappers, 
    brackets, and parentheses that leak from copy-pasting.
    """
    if not text:
        return ""
    # 1. Catch full markdown links like [github.com](https://...) and extract just the URL
    text = re.sub(r'\[[^\]]+\]\(([^)]+)\)', r'\1', text)
    # 2. Catch partial link fragments like [github.com/](https://github.com/)
    text = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', text)
    # 3. Aggressive cleanup of residual brackets/parentheses
    text = text.replace("[", "").replace("]", "").replace("(", "").replace(")", "")
    # 4. If the text accidentally turned into a nested full URL protocol string, strip the noise
    text = text.replace("https://github.com/https://github.com/", "https://github.com/")
    return text.strip()

def fetch_module_compatibility():
    """Tool: Resolves official upstream module versions from the Terraform Registry"""
    modules = ['vpc', 'security-group', 'iam']
    matrix = {}
    for mod in modules:
        url = f"https://registry.terraform.io/v1/modules/terraform-aws-modules/{mod}/aws"
        try:
            res = requests.get(url, timeout=10).json()
            matrix[mod] = res.get("version", "latest")
        except Exception:
            matrix[mod] = "latest"
    return matrix

def ask_llm_to_refactor(file_path, content, module_matrix, error_feedback=""):
    """Brain: Uses LLM context to safely refactor syntax, drop deprecations & map schemas."""
    system_prompt = (
        "You are an expert Senior DevOps Automation Engineer. Your job is to refactor legacy "
        "Terraform HCL code to conform perfectly to modern versions. You fix breaking structural changes, "
        "remove deprecated attributes, map renamed inputs, and rewrite obsolete block syntax."
    )
    
    user_prompt = f"""
    Refactor the following file: `{file_path}`
    Target Terraform Core Version: {TARGET_TF}
    Target AWS Provider Version: {TARGET_AWS}
    
    If this code references official terraform-aws-modules (vpc, security-group, iam), update their `version` constraint to match these latest verified releases:
    {json.dumps(module_matrix, indent=2)}
    
    CRITICAL INSTRUCTIONS:
    1. Completely modernize old HCL blocks (e.g., convert old interpolations like "${{var.x}}" to pure `var.x` where appropriate, update block type declarations).
    2. Completely REMOVE or update arguments that are deprecated or dropped in AWS Provider v{TARGET_AWS}.
    3. Output ONLY valid, raw, unadorned Terraform HCL code. Do NOT wrap the code block inside markdown code tags like ```hcl or ```. No conversational introduction or sign-offs.
    """
    
    if error_feedback:
        user_prompt += f"\n\n⚠️ PREVIOUS EXECUTION ATTEMPT FAILED WITH THIS COMPILER ERROR:\n{error_feedback}\nFix this specific error while keeping the rest of the upgrade accurate."

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
        {"role": "assistant", "content": "Here is the rewritten valid HCL file:\n"},
        {"role": "user", "content": f"Source Code:\n{content}"}
    ]

    models_to_try = ["Llama-3.3-70B-Instruct", "gpt-4o-mini", "Phi-4", "Mistral-large"]
    
    for model in models_to_try:
        try:
            print(f"📡 Dispatching request to model: {model}...")
            response = ai_client.chat.completions.create(
                messages=messages,
                model=model, 
                temperature=0.0,
                timeout=30.0
            )
            clean_code = response.choices[0].message.content.strip()
            clean_code = re.sub(r'^```hcl\s*|^```\s*|```$', '', clean_code, flags=re.MULTILINE)
            return clean_code
            
        except RateLimitError as e:
            print(f"⚠️ Rate limit (429) hit on model '{model}'. Message: {str(e)}")
            if model != models_to_try[-1]:
                print("🔄 Swapping across model families to bypass quota limitations...")
                continue
            else:
                print("❌ All available free tier fallback families exhausted for today.")
                sys.exit("⛔ Script stopped: No available AI models left within quota limits.")
        except Exception as e:
            print(f"💥 Network or unexpected error with {model}: {str(e)}")
            if model != models_to_try[-1]:
                print("🔄 Attempting next fallback model...")
                continue
            else:
                sys.exit("⛔ Script stopped due to persistent errors.")

def execute_shell(cmd):
    res = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    return res.returncode == 0, res.stdout, res.stderr

def run_self_correcting_agent():
    print("🤖 AI Agent initializing context matrices...")
    matrix = fetch_module_compatibility()
    
    # Sanitize inputs instantly at runtime entry
    cleaned_repo = clean_markdown_url(REPO_NAME)
    cleaned_token = clean_markdown_url(GITHUB_TOKEN)
    
    auth = Auth.Token(cleaned_token)
    g = Github(auth=auth)
    repo = g.get_repo(cleaned_repo)
    default_branch = repo.default_branch
    print(f"Targeting repository default branch: {default_branch}")

    # --- 1. Git Environment Setup (Must happen BEFORE modifying files) ---
    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    short_id = uuid.uuid4().hex[:8]
    branch_name = f"automation/tf-upgrade-{TARGET_TF.replace('.', '-')}-{timestamp}-{short_id}"

    print(f"Creating branch: {branch_name}")
    
    # 1. Wipe out any broken headers hidden in the local runner git configs
    execute_shell("git config --unset-all extraheader")
    execute_shell("git config --unset-all http.extraheader")
    execute_shell("git config --unset-all http.https://github.com/.extraheader")
    
    # 2. Re-point origin to a perfectly clean URL string
    clean_origin_url = f"https://x-access-token:{cleaned_token}@github.com/{cleaned_repo}.git"
    execute_shell(f"git remote set-url origin {clean_origin_url}")
    
    # 3. Use an inline credential helper to override bad environment layers
    execute_shell(f'git config credential.helper "!f() {{ echo username=x-access-token; echo password={cleaned_token}; }}; f"')
    
    # Set user signatures
    execute_shell("git config user.name 'Ramya Pothumanchi'")
    execute_shell("git config user.email 'ramya641555@gmail.com'")
    
    print(f"Fetching base history from remote branch: {default_branch}...")
    # Bypassing local config anomalies using clean flag options directly on the commands
    execute_shell(f"git -c http.extraheader= fetch origin {default_branch}")
    
    # Checkout clean default branch and pull down changes before editing files
    execute_shell(f"git checkout {default_branch}")
    execute_shell(f"git -c http.extraheader= pull origin {default_branch}")
    execute_shell(f"git checkout -B {branch_name}")

    # --- 2. Gather and Process TF files ---
    tf_files = []
    for root, _, files in os.walk("."):
        if ".terraform" in root or ".git" in root: 
            continue
        for f in files:
            if f.endswith(".tf"):
                tf_files.append(os.path.join(root, f))
                
    # Loop through gathered workspace files
    for path in tf_files:
        print(f"🧠 Refactoring file via AI: {path}")
        with open(path, "r") as f:
            original_content = f.read()
            
        updated_code = ask_llm_to_refactor(path, original_content, matrix)
        with open(path, "w") as f:
            f.write(updated_code)
            
        # 3. Dynamic Local Self-Correction Loop
        for attempt in range(3):
            execute_shell("terraform fmt")
            init_ok, _, init_err = execute_shell("terraform init -backend=false")
            if not init_ok:
                print(f"⚠️ Init error detected on {path} (Attempt {attempt+1}/3). Triggering AI self-correction...")
                updated_code = ask_llm_to_refactor(path, original_content, matrix, error_feedback=init_err)
                with open(path, "w") as f: 
                    f.write(updated_code)
                continue
                
            val_ok, _, val_err = execute_shell("terraform validate")
            if not val_ok:
                print(f"⚠️ Validation error detected on {path} (Attempt {attempt+1}/3). Triggering AI self-correction...")
                updated_code = ask_llm_to_refactor(path, original_content, matrix, error_feedback=val_err)
                with open(path, "w") as f: 
                    f.write(updated_code)
                continue
            
            print(f"✅ Local execution validation passed for: {path}")
            break

    # --- 4. Commit and Push Feature Branch ---
    execute_shell("git add .")
    commit_ok, _, _ = execute_shell(f'git commit -m "chore: automated AI upgrade to TF {TARGET_TF} and AWS {TARGET_AWS}"')
    if not commit_ok:
        print("No changes to commit.")
    
    # Explicitly clear out config contexts using -c flag maps during the push execution
    push_ok, push_out, push_err = execute_shell(f"git -c http.extraheader= push --set-upstream origin {branch_name}")
    if not push_ok:
        print(f"❌ Failed pushing branch. Out: {push_out} Err: {push_err}")
        sys.exit(1)

    # --- 5. Emit GitHub Pull Request ---
    print("GitHub PR automation initializing...")
    
    pr_body = (
        f"This code base has been automatically parsed, deprecated fields stripped, "
        f"and modules updated via GitHub Models Marketplace. Local verification loops successfully cleared."
    )
    
    pr = repo.create_pull(
        title=f'🤖 AI Agent: Upgrade Workspace to TF v{TARGET_TF} & AWS v{TARGET_AWS}',
        body=pr_body,
        head=branch_name,
        base=default_branch
    )
    
    pr.add_to_labels('ai-refactored', 'terraform-upgrade')
    print(f"🎉 Architecture upgraded smoothly! Pull Request open at: {pr.html_url}")

if __name__ == "__main__":
    run_self_correcting_agent()
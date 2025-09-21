# PR Review Agent

A single-file Python tool that analyzes pull requests (PRs) or merge requests (MRs) from **GitHub, GitLab, and Bitbucket** and provides automated code review feedback.

---

## ✨ Features
- Fetches PR/MR diffs (or accepts pasted raw diffs if network is blocked).
- Analyzes code for:
  - Readability & structure
  - Potential bugs or issues
  - Code quality scoring (0–100)
- Works entirely in **`main.py`**—no extra dependencies.

---

## 🖥️ How to Run
1. Install Python 3.8+.
2. Save `main.py` to a folder.
3. In a terminal:
   ```bash
   python main.py

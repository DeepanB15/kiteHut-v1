import os

code = r"""from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional, List, Tuple, Dict, Any
from git import Repo, GitCommandError, InvalidGitRepositoryError

from app.git_ops.models.changeset import (
    ChangeUnit,
    Changeset,
    ChangeStatus,
    ChangeSource,
)

logger = logging.getLogger("kitehut.git_change_detector")


class ChangeDetectionError(Exception):
    pass


class ChangeDetector:
    def __init__(self, repository_path: str):
        self.root = Path(repository_path).resolve()
        try:
            self.repo = Repo(self.root, search_parent_directories=True)
        except (InvalidGitRepositoryError, Exception) as error:
            raise ChangeDetectionError(
                f"Directory is not a valid Git repository: {self.root}"
            ) from error

    def detect_working_tree_changes(self) -> Changeset:
        units: List[ChangeUnit] = []

        # 1. Staged changes
        staged = self._get_staged_files()
        for file_path, diff_text in staged:
            units.append(ChangeUnit(
                path=file_path,
                status=ChangeStatus.MODIFIED,
                is_staged=True,
                is_unstaged=False,
                is_untracked=False,
                is_deleted=False,
                is_renamed=False,
                diff=diff_text,
                change_source=ChangeSource.STAGED,
            ))

        # 2. Unstaged modified & deleted files
        unstaged = self._get_unstaged_files()
        for file_path, diff_text, is_deleted in unstaged:
            units.append(ChangeUnit(
                path=file_path,
                status=ChangeStatus.MODIFIED if not is_deleted else ChangeStatus.DELETED,
                is_staged=False,
                is_unstaged=True,
                is_untracked=False,
                is_deleted=is_deleted,
                is_renamed=False,
                diff=diff_text,
                change_source=ChangeSource.WORKING_TREE,
            ))

        # 3. Untracked files
        untracked = self._get_untracked_files()
        for file_path in untracked:
            units.append(ChangeUnit(
                path=file_path,
                status=ChangeStatus.ADDED,
                is_staged=False,
                is_unstaged=False,
                is_untracked=True,
                is_deleted=False,
                is_renamed=False,
                diff=None,
                change_source=ChangeSource.WORKING_TREE,
            ))

        # 4. Handle renamed files
        renamed = self._get_renamed_files()
        for old_path, new_path, diff_text in renamed:
            existing_old = next((u for u in units if u.path == old_path), None)
            existing_new = next((u for u in units if u.path == new_path), None)

            if existing_old and not existing_new:
                existing_old.path = new_path
                existing_old.previous_path = old_path
                existing_old.is_renamed = True
            elif existing_new and not existing_old:
                existing_new.previous_path = old_path
                existing_new.is_renamed = True
            elif not existing_old and not existing_new:
                units.append(ChangeUnit(
                    path=new_path,
                    previous_path=old_path,
                    status=ChangeStatus.MODIFIED,
                    is_staged=False,
                    is_unstaged=False,
                    is_untracked=False,
                    is_deleted=False,
                    is_renamed=True,
                    diff=diff_text,
                    change_source=ChangeSource.WORKING_TREE,
                ))

        seen: Dict[str, ChangeUnit] = {}
        for u in units:
            seen[u.path] = u

        return Changeset.empty(str(self.root)).from_units(str(self.root), list(seen.values()))

    def detect_base_comparison_changes(self, base_revision: str) -> Changeset:
        try:
            base_commit = self.repo.commit(base_revision)
        except Exception as error:
            raise ChangeDetectionError(
                f"Invalid base revision '{base_revision}': {error}"
            ) from error

        try:
            diff_text = self.repo.git.diff(base_revision, "HEAD")
        except GitCommandError as error:
            raise ChangeDetectionError(
                f"Failed to compute diff against '{base_revision}': {error}"
            ) from error

        if not diff_text.strip():
            return Changeset.empty(str(self.root))

        units = self._parse_diff_to_units(diff_text, ChangeSource.BASE_COMPARISON)
        return Changeset.empty(str(self.root)).from_units(str(self.root), units)

    def detect_all_changes(self, base_revision: Optional[str] = None) -> Changeset:
        if base_revision:
            return self.detect_base_comparison_changes(base_revision)
        else:
            return self.detect_working_tree_changes()

    def _get_staged_files(self) -> List[Tuple[str, str]]:
        units: List[Tuple[str, str]] = []
        try:
            diff_text = self.repo.git.diff("--cached")
            if diff_text.strip():
                file_changes = self._parse_diff_files_for_staged(diff_text)
                for file_path, content in file_changes:
                    units.append((file_path, content))
        except GitCommandError:
            pass
        return units

    def _get_unstaged_files(self) -> List[Tuple[str, str, bool]]:
        units: List[Tuple[str, str, bool]] = []
        try:
            diff_text = self.repo.git.diff()
            if diff_text.strip():
                file_changes = self._parse_diff_files_unstaged(diff_text)
                for file_path, content, is_deleted in file_changes:
                    units.append((file_path, content, is_deleted))
        except GitCommandError:
            pass
        return units

    def _get_untracked_files(self) -> List[str]:
        return [str(f) for f in self.repo.untracked_files]

    def _get_renamed_files(self) -> List[Tuple[str, str, str]]:
        units: List[Tuple[str, str, str]] = []
        try:
            diff_text = self.repo.git.diff()
            if diff_text.strip():
                file_pairs = self._extract_rename_pairs(diff_text)
                for old_path, new_path in file_pairs:
                    try:
                        pair_diff = self.repo.git.diff(old_path, new_path)
                        units.append((old_path, new_path, pair_diff))
                    except GitCommandError:
                        pass
        except GitCommandError:
            pass
        return units

    def _parse_diff_to_units(self, diff_text: str, change_source: ChangeSource) -> List[ChangeUnit]:
        units: List[ChangeUnit] = []
        if not diff_text or not diff_text.strip():
            return units

        file_changes = self._parse_diff_files(diff_text)
        for file_path, diff_content, is_deleted, previous_path in file_changes:
            if is_deleted:
                status = ChangeStatus.DELETED
                is_renamed = False
            elif previous_path:
                status = ChangeStatus.MODIFIED
                is_renamed = True
            else:
                if diff_content and diff_content.startswith("+++ /dev/null"):
                    status = ChangeStatus.ADDED
                    is_renamed = False
                else:
                    status = ChangeStatus.MODIFIED
                    is_renamed = False

            units.append(ChangeUnit(
                path=file_path,
                status=status,
                is_staged=False,
                is_unstaged=False,
                is_untracked=False,
                is_deleted=is_deleted,
                is_renamed=is_renamed,
                diff=diff_content,
                change_source=change_source,
            ))

        return units

    def _parse_diff_files(self, diff_text: str) -> List[Tuple[str, str, bool, Optional[str]]]:
        file_changes: List[Tuple[str, str, bool, Optional[str]]

# GraphQL query fragments and queries

# Lightweight performer fragment for bulk lookup and sync freshness checks
PERFORMER_SYNC_FRAGMENT = """
id
name
updated_at
stash_ids {
    stash_id
    endpoint
}
"""

# Scene fragment for finding scenes by stash_id
SCENE_FRAGMENT = "id title stash_ids { stash_id endpoint }"

# Lightweight scene fragment for single-scene lookup (includes performer IDs for linking checks)
SCENE_LOOKUP_FRAGMENT = "id title stash_ids { stash_id endpoint } performers { id }"

# Scene fragment including updated_at for incremental duplicate cleanup
SCENE_UPDATED_FRAGMENT = "id title updated_at stash_ids { stash_id endpoint }"

# Scene fragment including fields required for provenance sync
SCENE_PROVENANCE_FRAGMENT = """
id
title
details
stash_ids {
    stash_id
    endpoint
}
tags {
    id
    name
}
custom_fields
"""

# Studio hierarchy and sync fragments
LOCAL_STUDIO_HIERARCHY_FRAGMENT = """
id
name
stash_ids {
    stash_id
    endpoint
}
tags {
    id
    name
}
child_studios {
    id
}
"""

LOCAL_STUDIO_SYNC_FRAGMENT = """
id
name
urls
aliases
details
image_path
updated_at
stash_ids {
    stash_id
    endpoint
}
tags {
    id
    name
    stash_ids {
        stash_id
        endpoint
    }
}
parent_studio {
    id
    name
}
child_studios {
    id
    name
}
"""

MISSING_STUDIO_SYNC_FRAGMENT = """
id
name
urls
aliases
details
image_path
updated_at
stash_ids {
    stash_id
    endpoint
}
tags {
    id
    name
}
parent_studio {
    id
    name
}
"""

# Tag sync fragments
LOCAL_TAG_SYNC_FRAGMENT = """
id
name
sort_name
aliases
description
updated_at
stash_ids {
    stash_id
    endpoint
}
parents {
    id
    name
}
children {
    id
    name
}
"""

MISSING_TAG_SYNC_FRAGMENT = """
id
name
sort_name
aliases
description
updated_at
stash_ids {
    stash_id
    endpoint
}
parents {
    id
    name
}
"""

# StashDB Queries
FIND_PERFORMER_QUERY = """
query FindPerformer($id: ID!) {
    findPerformer(id: $id) {
        id
        images {
            id
            url
        }
    }
}
"""

FIND_STUDIO_QUERY = """
query FindStudio($id: ID!) {
    findStudio(id: $id) {
        id
        images {
            id
            url
        }
    }
}
"""

LOCAL_SCENE_FINGERPRINT_FRAGMENT = """
id
updated_at
stash_ids {
    stash_id
    endpoint
}
files {
    duration
    fingerprints {
        type
        value
    }
}
"""

LOCAL_SCENE_NEEDS_MATCH_FRAGMENT = """
id
stash_ids {
    stash_id
    endpoint
}
"""

BULK_SCENE_UPDATE_MUTATION = """
mutation BulkSceneUpdate($input: BulkSceneUpdateInput!) {
    bulkSceneUpdate(input: $input) {
        id
    }
}
"""

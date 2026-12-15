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

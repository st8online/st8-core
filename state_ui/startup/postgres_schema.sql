CREATE TABLE ui_users (
    id text PRIMARY KEY,
    name text NOT NULL,
    username text NOT NULL UNIQUE,
    email text NOT NULL DEFAULT '',
    password_hash text,
    active boolean NOT NULL DEFAULT true,
    last_login_at timestamp,
    created_at timestamp,
    updated_at timestamp
);
CREATE INDEX ui_users_email_lower_idx ON ui_users (lower(email));

CREATE TABLE ui_groups (
    id text PRIMARY KEY,
    name text NOT NULL,
    code text UNIQUE,
    type text,
    is_admin boolean NOT NULL DEFAULT false,
    created_at timestamp,
    updated_at timestamp
);

CREATE TABLE ui_menu (
    id text PRIMARY KEY,
    type text NOT NULL CHECK (type IN ('folder', 'page')),
    label text NOT NULL,
    name text,
    icon text,
    parent_id text REFERENCES ui_menu(id) ON DELETE SET NULL DEFERRABLE INITIALLY DEFERRED,
    sort_order integer NOT NULL DEFAULT 10,
    page_source text,
    python_file text,
    collection_name text,
    report_code text,
    created_at timestamp,
    updated_at timestamp,
    CHECK ((type = 'folder' AND name IS NULL AND parent_id IS DISTINCT FROM id)
        OR (type = 'page' AND name IS NOT NULL AND parent_id IS NULL))
);
CREATE UNIQUE INDEX ui_menu_page_name_unique ON ui_menu (name) WHERE type = 'page';
CREATE INDEX ui_menu_parent_idx ON ui_menu (parent_id);

CREATE TABLE ui_user_groups (
    user_id text REFERENCES ui_users(id) ON DELETE CASCADE,
    group_id text REFERENCES ui_groups(id) ON DELETE CASCADE,
    position integer NOT NULL,
    PRIMARY KEY (user_id, group_id)
);
CREATE INDEX ui_user_groups_group_idx ON ui_user_groups (group_id);

CREATE TABLE ui_page_folders (
    page_id text REFERENCES ui_menu(id) ON DELETE CASCADE,
    folder_id text REFERENCES ui_menu(id) ON DELETE CASCADE,
    position integer NOT NULL,
    PRIMARY KEY (page_id, folder_id)
);
CREATE INDEX ui_page_folders_folder_idx ON ui_page_folders (folder_id);

CREATE TABLE ui_group_pages (
    group_id text REFERENCES ui_groups(id) ON DELETE CASCADE,
    page_id text REFERENCES ui_menu(id) ON DELETE CASCADE,
    position integer NOT NULL,
    permission_position integer,
    can_create boolean NOT NULL DEFAULT false,
    can_update boolean NOT NULL DEFAULT false,
    can_delete boolean NOT NULL DEFAULT false,
    PRIMARY KEY (group_id, page_id)
);
CREATE INDEX ui_group_pages_page_idx ON ui_group_pages (page_id);

CREATE TABLE IF NOT EXISTS ui_log_info (
    _id text PRIMARY KEY,
    occurred_at timestamp NOT NULL,
    user_id text NOT NULL,
    action text NOT NULL,
    object_type text NOT NULL,
    object_id text NOT NULL,
    object_name text NOT NULL,
    collection_name text NOT NULL,
    details text NOT NULL
);
CREATE INDEX IF NOT EXISTS ui_log_info_occurred_at_idx ON ui_log_info (occurred_at DESC, _id DESC);

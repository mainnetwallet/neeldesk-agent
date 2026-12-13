create table docs (
    coll text   not null,
    id   text   not null,
    ts   bigint not null,
    data jsonb  not null,
    primary key (coll, id)
);
create index docs_coll_ts on docs (coll, ts desc);
create index docs_data on docs using gin (data jsonb_path_ops);
-- One active plan or position per symbol per book, enforced by the database.
create unique index docs_one_active_trade on docs ((data->>'book'), (data->>'symbol'))
    where coll = 'trades' and data->>'active' = 'true';

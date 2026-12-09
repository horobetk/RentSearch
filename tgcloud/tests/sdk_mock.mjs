// Shared in-memory mock implementation for 'sdk', 'sdk/db', and 'sdk/fetch'

const globalState = (globalThis.__TGCLOUD_TEST_STATE__ ||= {
  tables: new Map(),
  apiCalls: [],
  fetchCalls: [],
  fetchResponder: async () => ({ ok: true, status: 200, json: async () => ({ users: {} }) }),
});

export function resetMockState() {
  globalState.tables.clear();
  globalState.apiCalls.length = 0;
  globalState.fetchCalls.length = 0;
  globalState.fetchResponder = async () => ({ ok: true, status: 200, json: async () => ({ users: {} }) });
}

export function getMockState() {
  return globalState;
}

function getTableStore(tbl) {
  const name = tbl.__tableName;
  if (!globalState.tables.has(name)) globalState.tables.set(name, []);
  return globalState.tables.get(name);
}

function evalCond(row, cond) {
  if (!cond) return true;
  if (cond.type === "eq") return row[cond.col.__prop] === cond.val;
  if (cond.type === "and") return cond.conds.every((c) => evalCond(row, c));
  return true;
}

export function table(tableName, cols) {
  const colDefs = {};
  for (const [prop, def] of Object.entries(cols)) {
    colDefs[prop] = { ...def, __prop: prop, __tableName: tableName };
  }
  colDefs.__tableName = tableName;
  return colDefs;
}

const makeCol = (type) => (sqlName, opts) => ({
  type,
  sqlName,
  opts,
  primaryKey: function () { return this; },
  notNull: function () { return this; },
  default: function (v) { this.defaultVal = v; return this; },
});

export const integer = makeCol("integer");
export const text = makeCol("text");
export const real = makeCol("real");

export function eq(col, val) {
  return { type: "eq", col, val };
}

export function and(...conds) {
  return { type: "and", conds };
}

export function sql(strings, ...exprs) {
  if (strings.join("").includes("+ 1") && exprs[0]?.__prop) {
    return { __incrementProp: exprs[0].__prop };
  }
  return { __sql: strings.join("?") };
}

export const db = {
  select() {
    return {
      from(tbl) {
        const rows = getTableStore(tbl);
        const q = {
          _cond: null,
          where(cond) { this._cond = cond; return this; },
          then(resolve, reject) {
            try {
              resolve(rows.filter((r) => evalCond(r, this._cond)).map((r) => ({ ...r })));
            } catch (e) {
              reject(e);
            }
          },
        };
        return q;
      },
    };
  },
  insert(tbl) {
    return {
      values(vals) {
        return {
          async run() {
            const store = getTableStore(tbl);
            store.push({ ...vals });
            return [vals];
          },
        };
      },
    };
  },
  update(tbl) {
    return {
      set(patch) {
        return {
          where(cond) {
            return {
              async run() {
                const store = getTableStore(tbl);
                let changed = 0;
                for (const row of store) {
                  if (evalCond(row, cond)) {
                    for (const [k, v] of Object.entries(patch)) {
                      if (v && typeof v === "object" && v.__incrementProp) {
                        row[k] = Number(row[v.__incrementProp] || 0) + 1;
                      } else {
                        row[k] = v;
                      }
                    }
                    changed++;
                  }
                }
                return { changes: changed };
              },
            };
          },
        };
      },
    };
  },
};

export const api = new Proxy(
  {},
  {
    get(_target, method) {
      return async (payload) => {
        globalState.apiCalls.push({ method: String(method), payload });
        return { ok: true, result: { message_id: globalState.apiCalls.length } };
      };
    },
  }
);

export async function fetch(url, opts) {
  globalState.fetchCalls.push({ url, opts });
  return await globalState.fetchResponder(url, opts);
}

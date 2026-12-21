// Выполняет тот же браузерный код формул в изолированном контексте Node.js.
const fs = require('node:fs');
const vm = require('node:vm');

const input = fs.readFileSync(0, 'utf8');
const context = vm.createContext({input}, {codeGeneration: {strings: true, wasm: false}});
const calculation = String.raw`
const payload = JSON.parse(input);
const rows = payload.rows;
const handlers = {};
const components = rows.map(data => ({getData: () => data, reformat: () => {}}));
const table = {
    constructor: {extendModule: () => {}},
    modules: {filter: {getFilters: () => []}},
    options: {sprCalculationId: 'api', sprCalculations: payload.rules},
    getRows: () => components,
    on: () => {}, getHeaderFilters: () => [], getSorters: () => [],
};
const window = {addEventListener: (name, handler) => {handlers[name] = handler;}};
const runtime = eval('(' + payload.runtime + ')')(table);
const output = [];
const errors = [];
for (const data of rows) {
    const key = String(data[payload.rules.key_field]);
    const fields = new Set([
        ...Object.keys(payload.rules.columns),
        ...Object.keys(payload.rules.cells[key] || {}),
    ]);
    const values = {};
    for (const field of fields) {
        try {
            const value = runtime.evaluate(data, field);
            if (value === undefined || typeof value === 'function' ||
                typeof value === 'symbol' || typeof value === 'bigint') {
                throw new Error('Результат должен быть JSON-значением');
            }
            values[field] = JSON.parse(JSON.stringify(value, (key, item) => {
                if (typeof item === 'number' && !Number.isFinite(item)) {
                    throw new Error('Результат не является конечным числом');
                }
                return item;
            }));
        } catch (error) {
            errors.push(String(data._id) + ' / ' + field + ': ' + error.message);
        }
    }
    output.push({id: String(data._id), values});
}
JSON.stringify({rows: output, errors});
`;

try {
    process.stdout.write(vm.runInContext(calculation, context, {timeout: 30000}));
} catch (error) {
    process.stderr.write(String(error.message || error));
    process.exitCode = 1;
}

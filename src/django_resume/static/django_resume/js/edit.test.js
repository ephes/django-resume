import {afterEach, beforeEach, describe, expect, test, vi} from 'vitest';
import {screen, fireEvent} from '@testing-library/dom';
import '@testing-library/jest-dom';

// Import the web components
import './edit.js';

describe('BadgeEditor', () => {
    let component;

    beforeEach(() => {
        document.body.innerHTML = `
            <editable-form><form>
              <input type="hidden" id="badge-hidden-input" value='["Python", "Django"]' />
            </form><badge-editor input-field-id="badge-hidden-input"></badge-editor></editable-form>
        `;

        component = document.querySelector('badge-editor');
        // Mock window.alert
        vi.spyOn(window, 'alert').mockImplementation(() => {
        });
    });

    test('should render initial badges correctly', () => {
        const badges = screen.getAllByText(/Python|Django/);
        expect(badges.length).toBe(2);
    });

    test('should add a new badge', async () => {
        const input = screen.getByPlaceholderText('Add badge');
        const addButton = screen.getByText('Add');

        // Add a new badge
        fireEvent.change(input, {target: {value: 'JavaScript'}});
        fireEvent.click(addButton);

        // Check that the badge was added to the list
        const newBadge = screen.getByText('JavaScript');
        expect(newBadge).toBeInTheDocument();
    });

    test('should prevent adding duplicate badges', () => {
        const input = screen.getByPlaceholderText('Add badge');
        const addButton = screen.getByText('Add');

        // Try to add an existing badge
        fireEvent.change(input, {target: {value: 'Python'}});
        fireEvent.click(addButton);

        // Check for an alert
        expect(component.querySelector('[role="alert"]').textContent).toBe('Badge already exists.');
    });

    test('should update hidden input field when badge is added', () => {
        const input = screen.getByPlaceholderText('Add badge');
        const addButton = screen.getByText('Add');

        // Add a new badge
        fireEvent.change(input, {target: {value: 'JavaScript'}});
        fireEvent.click(addButton);

        // Check that the hidden input is updated
        const hiddenInput = document.getElementById('badge-hidden-input');
        expect(hiddenInput.value).toBe(JSON.stringify(['Python', 'Django', 'JavaScript']));
    });

    test('should remove a badge when delete button is clicked', () => {
        const deleteButton = screen.getAllByRole('button', {name: /delete/i})[0];

        // Delete the first badge
        fireEvent.click(deleteButton);

        // Check that the badge was removed
        const deletedBadge = screen.queryByText('Python');
        expect(deletedBadge).not.toBeInTheDocument();
    });
});


beforeAll(() => {
    class DataTransferMock {
        constructor() {
            this.files = [];
            this.items = {
                add: (file) => {
                    this.files.push(file);
                },
                remove: (index) => {
                    this.files.splice(index, 1);
                },
                get length() {
                    return this.files.length;
                },
            };
        }
    }

    global.DataTransfer = DataTransferMock;
});

describe('EditableForm', () => {
    let component;

    beforeEach(() => {
        document.body.innerHTML = `
            <editable-form id="test-form">
              <form id="form-test" hx-post="/submit-url" hx-target="#test-form" hx-swap="outerHTML">
                <input type="hidden" data-field="title" name="title" value="Original Title">
                <input type="file" id="avatar-img" style="display:none;" name="avatar_img" accept="image/*"/>
                <input type="hidden" data-field="avatar_alt" name="avatar_alt" value="Original Alt">
              </form>
              <header>
                <div>
                  <h1 contenteditable="true" data-field="title">Original Title</h1>
                </div>
              </header>
              <div class="stack">
                <div id="avatar-container" class="avatar-container">
                  <div class="stack">
                    <img class="avatar editable-avatar" data-field="avatar_img" src="" alt="Original Alt">
                    <p contenteditable="true" data-field="avatar_alt">Original Alt</p>
                  </div>
                </div>
                <div>
                  <button id="submit-button" type="submit">Submit</button>
                </div>
              </div>
            </editable-form>
        `;

        // Mock HTMX
        window.htmx = {
            trigger: vi.fn(),
        };

        component = document.querySelector('editable-form');
    });

    test('should render the component correctly', () => {
        const editableForm = document.querySelector('editable-form');
        expect(editableForm).toBeInTheDocument();

        const formElement = editableForm.querySelector('form');
        expect(formElement).toBeInTheDocument();

        const contentEditableTitle = screen.getByText('Original Title');
        expect(contentEditableTitle).toBeInTheDocument();

        const hiddenInputTitle = formElement.querySelector('input[type="hidden"][data-field="title"]');
        expect(hiddenInputTitle).toBeInTheDocument();
        expect(hiddenInputTitle.value).toBe('Original Title');
    });

    afterEach(() => {
        document.body.replaceChildren();
        vi.restoreAllMocks();
    });

    test('an external Save button works when an integration supplies no form id', () => {
        component.remove();
        const form = component.querySelector('form');
        form.removeAttribute('id');
        component.querySelector('button').removeAttribute('form');
        const existing = document.createElement('div');
        existing.id = 'editable-form-1';
        document.body.append(existing, component);
        const submitted = vi.fn((event) => event.preventDefault());
        form.addEventListener('submit', submitted);
        component.querySelector('button').click();
        expect(submitted).toHaveBeenCalledTimes(1);
        expect(component.querySelector('button').form).toBe(form);
        expect(existing.id).toBe('editable-form-1');
    });

    test('an external Save button owns a form whose fields include one named "id"', () => {
        // Item forms post their item id as name="id", which shadows form.id.
        component.remove();
        const form = component.querySelector('form');
        const idInput = document.createElement('input');
        idInput.type = 'hidden';
        idInput.name = 'id';
        idInput.value = 'item-1';
        form.append(idInput);
        // Browsers let named controls override form properties; jsdom does not.
        Object.defineProperty(form, 'id', {configurable: true, get: () => idInput});
        component.querySelector('button').removeAttribute('form');
        document.body.append(component);
        const submitted = vi.fn((event) => event.preventDefault());
        form.addEventListener('submit', submitted);
        component.querySelector('button').click();
        expect(component.querySelector('button').getAttribute('form')).toBe('form-test');
        expect(component.querySelector('button').form).toBe(form);
        expect(submitted).toHaveBeenCalledTimes(1);
    });

    test.each(['click', 'native submit', 'requestSubmit'])(
        '%s synchronizes text and HTML before one submit reaches HTMX', (method) => {
            const form = component.querySelector('form');
            component.querySelector('[data-field="title"][contenteditable]').innerHTML = ' New &amp; <b>bold</b> ';
            const rich = document.createElement('div');
            rich.contentEditable = 'true';
            rich.setAttribute('contenteditable', 'true');
            rich.dataset.field = 'description';
            rich.dataset.type = 'html';
            rich.innerHTML = ' <b>Rich &amp; text</b> ';
            component.append(rich);
            const hidden = document.createElement('input');
            hidden.type = 'hidden';
            hidden.name = 'description';
            hidden.dataset.field = 'description';
            form.append(hidden);
            const submissions = [];
            // Stand in for HTMX's bubbling submit listener and serialization.
            form.addEventListener('submit', (event) => {
                event.preventDefault();
                submissions.push(Object.fromEntries(new FormData(form)));
            });
            if (method === 'click') component.querySelector('button').click();
            if (method === 'native submit') fireEvent.submit(form);
            if (method === 'requestSubmit') form.requestSubmit();
            expect(submissions).toHaveLength(1);
            expect(submissions[0]).toMatchObject({title: 'New & bold', description: '<b>Rich &amp; text</b>'});
            expect(window.htmx.trigger).not.toHaveBeenCalled();
        }
    );

    test.each(['click', 'requestSubmit'])('%s preserves native constraint validation', (method) => {
        const form = component.querySelector('form');
        const required = document.createElement('input');
        required.required = true;
        form.append(required);
        const submitted = vi.fn((event) => event.preventDefault());
        form.addEventListener('submit', submitted);
        if (method === 'click') component.querySelector('button').click();
        else form.requestSubmit();
        expect(submitted).not.toHaveBeenCalled();
        expect(window.htmx.trigger).not.toHaveBeenCalled();
        required.value = 'valid';
        if (method === 'click') component.querySelector('button').click();
        else form.requestSubmit();
        expect(submitted).toHaveBeenCalledTimes(1);
    });

    test('reconnections own one set of listeners and detached controls do no work', () => {
        const form = component.querySelector('form');
        const hidden = component.querySelector('input[data-field="title"]');
        const titleWrite = vi.spyOn(hidden, 'value', 'set');
        component.remove();
        const checkbox = document.createElement('input');
        checkbox.type = 'checkbox';
        checkbox.dataset.field = 'enabled';
        const enabled = document.createElement('input');
        enabled.type = 'hidden';
        enabled.dataset.field = 'enabled';
        form.append(enabled);
        component.append(checkbox);
        const toggleWrite = vi.spyOn(enabled, 'value', 'set');
        document.body.append(component);
        for (let i = 0; i < 3; i++) {
            component.remove();
            document.body.append(component);
        }
        const preview = component.querySelector('.editable-avatar');
        const fileInput = component.querySelector('input[type="file"]');
        const picker = vi.spyOn(fileInput, 'click').mockImplementation(() => {});
        const read = vi.fn();
        vi.spyOn(window, 'FileReader').mockImplementation(function () {
            return {readAsDataURL: read, abort: vi.fn()};
        });
        Object.defineProperty(fileInput, 'files', {value: [new File(['image'], 'synthetic.png')], configurable: true});
        form.addEventListener('submit', (event) => event.preventDefault());
        component.querySelector('button').click();
        fireEvent.change(checkbox, {target: {checked: true}});
        fireEvent.click(preview);
        fireEvent.change(fileInput);
        expect(titleWrite).toHaveBeenCalledTimes(1);
        expect(toggleWrite).toHaveBeenCalledTimes(2);
        expect(enabled.value).toBe('on');
        expect(picker).toHaveBeenCalledTimes(1);
        expect(read).toHaveBeenCalledTimes(1);
        component.remove();
        fireEvent.submit(form);
        fireEvent.change(checkbox);
        fireEvent.click(preview);
        fireEvent.change(fileInput);
        expect(titleWrite).toHaveBeenCalledTimes(1);
        expect(toggleWrite).toHaveBeenCalledTimes(2);
        expect(picker).toHaveBeenCalledTimes(1);
        expect(read).toHaveBeenCalledTimes(1);
    });

    function controlledReaders(onRead = () => {}) {
        const readers = [];
        vi.spyOn(window, 'FileReader').mockImplementation(function () {
            const reader = {
                readAsDataURL: vi.fn(onRead), abort: vi.fn(),
                complete(value) { this.onload({target: {result: value}}); }
            };
            readers.push(reader);
            return reader;
        });
        return readers;
    }

    function select(file) {
        const input = component.querySelector('input[type="file"]');
        Object.defineProperty(input, 'files', {value: file ? [file] : [], configurable: true});
        fireEvent.change(input);
        return input;
    }

    test('the newest selected file owns the preview, including stale error and abort callbacks', () => {
        const readers = controlledReaders();
        const first = new File(['A'], 'a.png');
        const second = new File(['B'], 'b.png');
        select(first);
        const input = select(second);
        expect(readers[0].abort).toHaveBeenCalledTimes(1);
        readers[1].complete('data:image/png;base64,Qg==');
        readers[0].complete('data:image/png;base64,QQ==');
        readers[0].onerror();
        readers[0].onabort();
        expect(component.querySelector('img').src).toBe('data:image/png;base64,Qg==');
        expect(input.files[0]).toBe(second);
        expect(component.querySelector('[role="status"]')?.textContent || '').toBe('');
    });

    test.each(['error', 'abort', 'throw'])('read %s preserves selection and prior preview with one bounded message', (failure) => {
        const readers = controlledReaders(() => {
            if (failure === 'throw') throw new Error('private diagnostic');
        });
        const file = new File(['A'], 'synthetic.png');
        const preview = component.querySelector('img');
        preview.src = 'data:image/png;base64,b2xk';
        const input = select(file);
        const active = readers.at(-1);
        if (failure === 'error') active.onerror();
        if (failure === 'abort') active.onabort();
        expect(input.files[0]).toBe(file);
        expect(preview.src).toBe('data:image/png;base64,b2xk');
        const status = component.querySelector('[role="status"]');
        expect(status.textContent).toMatch(/preview/i);
        expect(status.textContent.length).toBeLessThan(150);
        expect(status.textContent).not.toContain('private diagnostic');
        select(file);
        expect(component.querySelectorAll('[role="status"]').length).toBeLessThanOrEqual(1);
    });

    test('clearing a selection and disconnecting invalidate pending readers', () => {
        const readers = controlledReaders();
        const file = new File(['A'], 'a.png');
        const preview = component.querySelector('img');
        select(file);
        select(null);
        expect(readers[0].abort).toHaveBeenCalledTimes(1);
        readers[0].complete('data:image/png;base64,QQ==');
        expect(preview.getAttribute('src')).toBe('');
        select(file);
        component.remove();
        expect(readers[1].abort).toHaveBeenCalledTimes(1);
        document.body.append(component);
        readers[1].complete('data:image/png;base64,QQ==');
        expect(preview.getAttribute('src')).toBe('');
    });

    test('should update hidden inputs when contenteditable fields are edited and form is submitted', () => {
        const contentEditableTitle = screen.getByText('Original Title');

        // Simulate editing the contenteditable element
        contentEditableTitle.textContent = 'Updated Title';

        component.querySelector('form').addEventListener('submit', (event) => event.preventDefault());
        // Simulate clicking the submit button
        const submitButton = screen.getByText('Submit');
        fireEvent.click(submitButton);

        // Check that the hidden input is updated
        const hiddenInputTitle = document.querySelector('input[type="hidden"][data-field="title"]');
        expect(hiddenInputTitle.value).toBe('Updated Title');

        // HTMX observes the native submit event; the component must not synthesize another.
        expect(window.htmx.trigger).not.toHaveBeenCalled();
    });

    test('should open file picker when clicking on the preview image', () => {
        const fileInput = document.getElementById('avatar-img');
        const previewImage = screen.getByAltText('Original Alt');

        // Mock the click function of file input
        vi.spyOn(fileInput, 'click').mockImplementation(() => {});

        // Simulate clicking on the preview image
        fireEvent.click(previewImage);

        // Check that fileInput.click() was called
        expect(fileInput.click).toHaveBeenCalled();
    });

    test('should update preview image when a file is selected', () => {
        const fileInput = document.getElementById('avatar-img');
        const previewImage = screen.getByAltText('Original Alt');

        // Create a mock File
        const file = new File(['dummy content'], 'example.png', { type: 'image/png' });

        // Mock FileReader
        const fileReaderMock = {
            onload: null,
            abort: vi.fn(),
            readAsDataURL: function () {
                this.onload({ target: { result: 'data:image/png;base64,dummydata' } });
            },
        };
        vi.spyOn(window, 'FileReader').mockImplementation(function () { return fileReaderMock; });

        // Directly set the files property
        Object.defineProperty(fileInput, 'files', {
            value: [file],
            writable: false,
        });

        // Simulate change event
        fireEvent.change(fileInput);

        // Check that the preview image src is updated
        expect(previewImage.src).toBe('data:image/png;base64,dummydata');
    });

    function drop(preview, file) {
        // Construct the event independently of the DataTransfer API under test.
        const event = new Event('drop', {bubbles: true, cancelable: true});
        Object.defineProperty(event, 'dataTransfer', {value: {files: [file]}});
        fireEvent(preview, event);
    }

    test.each(['construct', 'add', 'assign', 'ignored assignment'])(
        'failed drop (%s) preserves the actual file and preview and requests the picker', (failure) => {
            const readers = controlledReaders();
            const input = component.querySelector('input[type="file"]');
            const preview = component.querySelector('img');
            const oldFile = new File(['old'], 'old.png');
            const dropped = new File(['new'], 'new.png');
            preview.src = 'data:image/png;base64,b2xk';
            Object.defineProperty(input, 'files', {
                configurable: true,
                get: () => [oldFile],
                set: () => {
                    if (failure === 'assign') throw new Error('synthetic assignment failure');
                }
            });
            vi.spyOn(window, 'DataTransfer').mockImplementation(function () {
                if (failure === 'construct') throw new Error('synthetic construction failure');
                return {files: [dropped], items: {add() {
                    if (failure === 'add') throw new Error('synthetic add failure');
                }}};
            });
            drop(preview, dropped);
            expect(input.files[0]).toBe(oldFile);
            expect(preview.src).toBe('data:image/png;base64,b2xk');
            expect(readers).toHaveLength(0);
            expect(component.querySelector('[role="status"]').textContent).toMatch(/file picker/i);
            expect(preview).not.toHaveClass('drag-over');
        }
    );

    test('successful drop commits the exact file before reading and replaces SVG previews with owned listeners', () => {
        const readers = controlledReaders((file) => {
            expect(input.files[0]).toBe(file);
        });
        const input = component.querySelector('input[type="file"]');
        component.querySelector('img').outerHTML = '<svg class="editable-avatar" data-field="avatar_img" width="110" height="100"></svg>';
        // Reconnect so the SVG is the preview bound by the component.
        component.remove();
        document.body.append(component);
        const preview = component.querySelector('svg');
        let files = [];
        Object.defineProperty(input, 'files', {get: () => files, set: (value) => {files = value;}, configurable: true});
        const dropped = new File(['image'], 'synthetic.png', {type: 'image/png'});
        fireEvent.dragOver(preview);
        expect(preview).toHaveClass('drag-over');
        drop(preview, dropped);
        expect(input.files[0]).toBe(dropped);
        expect(readers).toHaveLength(1);
        expect(readers[0].readAsDataURL).toHaveBeenCalledWith(dropped);
        readers[0].complete('data:image/png;base64,aW1hZ2U=');
        const replacement = component.querySelector('img');
        expect(replacement.src).toBe('data:image/png;base64,aW1hZ2U=');
        expect(replacement).toHaveAttribute('width', '110');
        expect(replacement).toHaveAttribute('height', '100');
        const picker = vi.spyOn(input, 'click').mockImplementation(() => {});
        fireEvent.click(replacement);
        expect(picker).toHaveBeenCalledTimes(1);
        component.remove();
        fireEvent.click(replacement);
        expect(picker).toHaveBeenCalledTimes(1);
    });
});

function badgeForm(value, revision = 'revision') {
    const owner = document.createElement('editable-form');
    owner.innerHTML = `<form><input type="hidden" id="shared-badges" name="badges">
        <input type="hidden" name="edit_revision" value="${revision}"></form>
        <badge-editor input-field-id="shared-badges"></badge-editor><button type="submit">Save</button>`;
    owner.querySelector('[name="badges"]').value = JSON.stringify(value);
    document.body.append(owner);
    return owner;
}

describe('form ownership', () => {
    afterEach(() => {document.body.replaceChildren(); vi.restoreAllMocks();});

    test('badge additions and deletions stay in the owning form despite duplicate fragment ids', () => {
        const first = badgeForm(['First'], 'first-revision');
        const second = badgeForm(['Second'], 'second-revision');
        const badge = second.querySelector('badge-editor');
        expect(badge.querySelector('.badge-name').textContent).toBe('Second');
        badge.querySelector('input').value = 'Local';
        badge.querySelector('li:last-child button').click();
        badge.querySelector('.badge-delete-button').click();
        expect(new FormData(second.querySelector('form')).get('badges')).toBe('["Local"]');
        expect(new FormData(second.querySelector('form')).get('edit_revision')).toBe('second-revision');
        expect(first.querySelector('[name="badges"]').value).toBe('["First"]');
    });

    test.each(['missing', 'ambiguous', 'text'])('invalid %s badge target refuses edits visibly', (kind) => {
        const owner = badgeForm(['Stored']);
        owner.remove();
        const hidden = owner.querySelector('[name="badges"]');
        if (kind === 'missing') hidden.removeAttribute('id');
        if (kind === 'ambiguous') hidden.after(hidden.cloneNode());
        if (kind === 'text') hidden.type = 'text';
        document.body.append(owner);
        expect(owner.querySelector('badge-editor [role="alert"]').textContent).toMatch(/target/i);
        owner.querySelector('badge-editor .badge-delete-button')?.click();
        expect(hidden.value).toBe('["Stored"]');
    });

    test('all named or data-field checkboxes project at change and before submit after reconnect', () => {
        const owner = document.createElement('editable-form');
        owner.innerHTML = `<form><input type="hidden" name="one" data-field="one" value="on">
          <input type="hidden" name="two" value="on"></form>
          <input type="checkbox" data-field="one"><input type="checkbox" name="two">
          <button type="submit">Save</button>`;
        document.body.append(owner);
        for (let i = 0; i < 3; i++) {owner.remove(); document.body.append(owner);}
        const checks = owner.querySelectorAll('[type="checkbox"]');
        const hiddens = owner.querySelectorAll('[type="hidden"]');
        const write = vi.spyOn(hiddens[1], 'value', 'set');
        fireEvent.change(checks[1], {target: {checked: true}});
        expect(write).toHaveBeenCalledTimes(1);
        expect(hiddens[1].value).toBe('on');
        checks[1].checked = false; // No change event, as with programmatic updates.
        const form = owner.querySelector('form');
        const submissions = [];
        form.addEventListener('submit', event => {
            event.preventDefault(); submissions.push(Object.fromEntries(new FormData(form)));
        });
        form.requestSubmit();
        expect(submissions).toEqual([{one: '', two: ''}]);
    });
});

describe('badge drafts', () => {
    afterEach(() => {document.body.replaceChildren(); vi.restoreAllMocks();});

    test.each(['click', 'requestSubmit', 'enter'])(
        '%s commits pending text before serialization exactly once after reconnect', (method) => {
            const owner = badgeForm(['Stored']);
            for (let i = 0; i < 3; i++) {owner.remove(); document.body.append(owner);}
            const badge = owner.querySelector('badge-editor');
            badge.querySelector('input').value = ' Pending ';
            const form = owner.querySelector('form');
            const submissions = [];
            form.addEventListener('submit', e => {
                e.preventDefault(); submissions.push(new FormData(form).get('badges'));
            });
            if (method === 'click') owner.querySelector('button[type="submit"]').click();
            else if (method === 'requestSubmit') form.requestSubmit();
            else {fireEvent.keyDown(badge.querySelector('input'), {key: 'Enter'}); form.requestSubmit();}
            expect(submissions).toEqual(['["Stored","Pending"]']);
            expect(Array.from(badge.querySelectorAll('.badge-name'), el => el.textContent)).toEqual(['Stored', 'Pending']);
            expect(badge.querySelector('input').value).toBe('');
        }
    );

    test.each(['Stored', 'x'.repeat(1025)])('invalid pending badge blocks submit and preserves text', text => {
        vi.spyOn(window, 'alert').mockImplementation(() => {});
        const owner = badgeForm(['Stored']);
        const input = owner.querySelector('badge-editor input');
        input.value = text;
        const serialized = vi.fn(e => e.preventDefault());
        owner.querySelector('form').addEventListener('submit', serialized);
        owner.querySelector('form').requestSubmit();
        expect(serialized).not.toHaveBeenCalled();
        expect(input.value).toBe(text);
        expect(owner.querySelector('[name="badges"]').value).toBe('["Stored"]');
        expect(owner.querySelector('badge-editor [role="alert"]').textContent).not.toBe('');
        input.value = 'Fixed';
        owner.querySelector('form').requestSubmit();
        expect(serialized).toHaveBeenCalledTimes(1);
    });

    test.each([
        ['x'.repeat(1024), 'y'.repeat(1024)],
        Array(1024).fill('x'),
        Array(64).fill('🐍'.repeat(1024)),
    ].map(badges => [badges]))('boundary hydration preserves admitted badges', badges => {
        const owner = badgeForm(badges);
        expect(owner.querySelectorAll('.badge-name')).toHaveLength(badges.length);
        expect(owner.querySelector('[name="badges"]').value).toBe(JSON.stringify(badges));
    });

    test.each([Array(1025).fill('x'), Array(65).fill('x'.repeat(1024)), ['x'.repeat(1025)], [1]].map(badges => [badges]))(
        'oversized/invalid hydration refuses before creating badge subtrees and preserves data', badges => {
            const owner = badgeForm(badges);
            expect(owner.querySelectorAll('.badge-name')).toHaveLength(0);
            expect(owner.querySelector('badge-editor [role="alert"]').textContent).toMatch(/badge/i);
            expect(owner.querySelector('[name="badges"]').value).toBe(JSON.stringify(badges));
            const serialized = vi.fn(e => e.preventDefault());
            owner.querySelector('form').addEventListener('submit', serialized);
            owner.querySelector('form').requestSubmit();
            expect(serialized).not.toHaveBeenCalled();
            const clear = owner.querySelector('badge-editor .badge-clear-button');
            expect(owner.querySelectorAll('badge-editor .badge-clear-button')).toHaveLength(1);
            clear.click();
            expect(owner.querySelector('[name="badges"]').value).toBe('[]');
            expect(owner.querySelector('badge-editor .badge-clear-button')).toBeNull();
            owner.querySelector('badge-editor input').value = 'Fresh';
            owner.querySelector('form').requestSubmit();
            expect(serialized).toHaveBeenCalledTimes(1);
            expect(owner.querySelector('[name="badges"]').value).toBe('["Fresh"]');
        }
    );

    test('a non-JSON legacy value offers the same explicit clear recovery', () => {
        const owner = badgeForm([]);
        owner.remove();
        owner.querySelector('[name="badges"]').value = 'Python, Django';
        document.body.append(owner);
        expect(owner.querySelector('[name="badges"]').value).toBe('Python, Django');
        owner.querySelector('badge-editor .badge-clear-button').click();
        expect(owner.querySelector('[name="badges"]').value).toBe('[]');
        expect(owner.querySelector('badge-editor input.small-input')).not.toBeNull();
    });

    test('an admitted list cannot grow beyond the count or text budget', () => {
        for (const badges of [Array(1024).fill('x'), Array(64).fill('x'.repeat(1024))]) {
            const owner = badgeForm(badges);
            owner.querySelector('badge-editor input').value = 'extra';
            owner.querySelector('badge-editor li:last-child button').click();
            expect(owner.querySelectorAll('.badge-name')).toHaveLength(badges.length);
            expect(owner.querySelector('[name="badges"]').value).toBe(JSON.stringify(badges));
            expect(owner.querySelector('badge-editor [role="alert"]').textContent).not.toBe('');
            owner.remove();
        }
    });
});

describe('plain editor line breaks', () => {
    afterEach(() => document.body.replaceChildren());
    test.each([
        ['First<div>Second</div><div>Third</div>', 'First\nSecond\nThird'],
        ['<p>First</p><p>Second</p>', 'First\nSecond'],
        ['<p>First</p>\n  <p>Second</p>', 'First\nSecond'],
        ['First<br>Second<br><br>Fourth', 'First\nSecond\n\nFourth'],
        ['<div>First</div><div><br></div><div>Third</div>', 'First\n\nThird'],
        ['<div>First<br></div><div>Second</div>tail', 'First\nSecond\ntail'],
        ['&lt;widget&gt;<div>&lt;/widget&gt; &amp; text</div>', '<widget>\n</widget> & text'],
        ['<div><div>Nested</div><div>lines</div></div><p>End</p>', 'Nested\nlines\nEnd'],
    ])('projects structural plain text through every submit path: %s', (html, expected) => {
        for (const method of ['click', 'requestSubmit', 'submit']) {
            const owner = document.createElement('editable-form');
            owner.innerHTML = `<form><input type="hidden" name="text" data-field="text"></form>
                <div contenteditable="true" data-field="text"></div><button type="submit">Save</button>`;
            owner.querySelector('[contenteditable]').innerHTML = html;
            document.body.append(owner);
            const form = owner.querySelector('form');
            let submitted;
            form.addEventListener('submit', e => {e.preventDefault(); submitted = new FormData(form).get('text');});
            if (method === 'click') owner.querySelector('button').click();
            if (method === 'requestSubmit') form.requestSubmit();
            if (method === 'submit') fireEvent.submit(form);
            expect(submitted).toBe(expected);
            owner.remove();
        }
    });
});

test('an untouched rich editor submits its original hidden value', () => {
    const owner = document.createElement('editable-form');
    owner.innerHTML = `<form><input type="hidden" name="text" data-field="text"></form>
        <div contenteditable="true" data-field="text" data-type="html"></div>
        <button type="submit">Save</button>`;
    const form = owner.querySelector('form');
    const editor = owner.querySelector('[contenteditable]');
    const encoded = '  First &amp; team<br><br><br>Second\u00a0 ';
    form.elements.text.value = encoded;
    // The browser serializes the nonbreaking space as an entity.
    editor.innerHTML = encoded;
    document.body.append(owner);
    const submissions = [];
    form.addEventListener('submit', event => {
        event.preventDefault();
        submissions.push(new FormData(form).get('text'));
    });
    form.requestSubmit();
    editor.innerHTML = editor.innerHTML.replace('Second', 'Edited');
    form.requestSubmit();
    expect(submissions).toEqual([
        encoded,
        'First &amp; team<br><br><br>Edited&nbsp;',
    ]);
    owner.remove();
});

describe('editor controls and failed requests', () => {
    const announce = (type, target, detail) => target.dispatchEvent(
        new CustomEvent(type, {bubbles: true, cancelable: true, detail}));
    const load = (html) => {
        document.body.innerHTML = html;
        announce('htmx:load', document.body, {elt: document.body});
    };
    const leave = () => {
        const event = new Event('beforeunload', {cancelable: true});
        window.dispatchEvent(event);
        return event.defaultPrevented;
    };
    const fail = (type, verb, xhr = {}) =>
        announce(type, document.body, {xhr, requestConfig: {verb}});

    beforeEach(() => {
        vi.spyOn(window, 'alert').mockImplementation(() => {});
        vi.spyOn(window, 'confirm').mockReturnValue(false);
    });
    afterEach(() => {
        vi.restoreAllMocks();
        document.body.replaceChildren();
    });

    test('icons are named buttons that react to the keyboard', () => {
        load(`<section>
            <div class="cluster"><h2> Work </h2><svg hx-get="/f"><use href="#edit"></use></svg></div>
            <svg id="add-icon" hx-get="/a"><use href="#add"></use></svg>
            <div id="item-1"><h3>Example Ltd</h3>
              <svg hx-get="/i"><use href="#edit"></use></svg>
              <svg hx-delete="/d"><use href="#delete"></use></svg></div>
            <div id="item-2"><p>Untitled</p><svg hx-get="/j"><use href="#edit"></use></svg></div>
        </section>`);
        const icons = screen.getAllByRole('button');
        expect(icons.map(icon => icon.getAttribute('aria-label'))).toEqual(
            ['Edit: Work', 'Add: Work', 'Edit: Example Ltd', 'Delete: Example Ltd', 'Edit']);
        const clicked = vi.fn();
        icons[2].addEventListener('click', clicked);
        for (const key of ['Enter', ' ', 'a']) fireEvent.keyDown(icons[2], {key});
        expect(icons[2]).toHaveAttribute('tabindex', '0');
        expect(clicked).toHaveBeenCalledTimes(2);
    });

    test('editable fields, title inputs and save buttons have names', () => {
        load(`<form hx-post="/t"><input type="hidden" name="edit_revision"><input name="title">
              <button type="submit"><svg></svg></button></form>
            <editable-form><form hx-post="/p"></form>
              <h3 contenteditable="true" data-field="company_name">Example</h3>
              <button type="submit">Save Entry</button></editable-form>`);
        expect(screen.getByRole('textbox', {name: 'Title'})).toBeInTheDocument();
        expect(screen.getByRole('textbox', {name: 'Company name'})).toBeInTheDocument();
        expect(screen.getByRole('button', {name: 'Save'})).toBeInTheDocument();
        expect(screen.getByRole('button', {name: 'Save Entry'})).toBeInTheDocument();
    });

    test('failed requests are reported', () => {
        fail('htmx:sendError', 'post');
        expect(window.alert.mock.lastCall[0]).toMatch(/changes were not saved.*could not be reached/);
        fail('htmx:responseError', 'post', {status: 500, responseText: '<h1>trace</h1>'});
        expect(window.alert.mock.lastCall[0]).toMatch(/changes were not saved.*status 500/);
        fail('htmx:responseError', 'delete', {status: 403});
        expect(window.alert.mock.lastCall[0]).toMatch(/Nothing was deleted.*status 403/);
        fail('htmx:responseError', 'get', {status: 404});
        expect(window.alert.mock.lastCall[0]).toMatch(/could not be opened.*status 404/);
        fail('htmx:responseError', 'delete', {status: 409, responseText: 'This item changed.'});
        expect(window.alert).toHaveBeenLastCalledWith('This item changed.');
    });

    test('unsaved input is not lost without a question', () => {
        const html = `<editable-form><form hx-post="/p"></form>
            <p contenteditable="true" data-field="text">Old</p></editable-form>`;
        load(html);
        expect(leave()).toBe(false);
        const form = document.querySelector('form');
        fireEvent.input(document.querySelector('p'));
        expect(leave()).toBe(true);

        const boosted = () => announce('htmx:beforeRequest', document.body, {boosted: true});
        expect(boosted()).toBe(false);
        window.confirm.mockReturnValue(true);
        expect(boosted()).toBe(true);
        expect(announce('htmx:beforeRequest', form, {boosted: false})).toBe(true);

        // A failed save keeps the input, a successful one may reload the page.
        announce('htmx:beforeOnLoad', form, {xhr: {status: 500}});
        expect(leave()).toBe(true);
        announce('htmx:beforeOnLoad', form, {xhr: {status: 200}});
        expect(leave()).toBe(false);

        // A refused form returns with the input and a message.
        load(html);
        const refused = document.querySelector('editable-form');
        refused.insertAdjacentHTML('beforeend', '<p class="error">Required</p>');
        announce('htmx:load', refused, {elt: refused});
        expect(leave()).toBe(true);
        refused.remove();
        expect(leave()).toBe(false);

        // The same for a form inside the content that comes back.
        load(`<section>${html}</section>`);
        expect(leave()).toBe(false);
        document.querySelector('editable-form')
            .insertAdjacentHTML('beforeend', '<p class="error">Invalid</p>');
        const section = document.querySelector('section');
        announce('htmx:load', section, {elt: section});
        expect(leave()).toBe(true);
    });

    test.each([['Delete Python', '["Python"]'], ['Clear badges', 'broken']])(
        'badges changed with "%s" count as unsaved input', (name, value) => {
            load(`<editable-form><form hx-post="/p"><input type="hidden" id="b" value='${value}'>
                </form><badge-editor input-field-id="b"></badge-editor></editable-form>`);
            expect(leave()).toBe(false);
            fireEvent.click(screen.getByRole('button', {name}));
            expect(leave()).toBe(true);
        });

    test('a dropped image counts as unsaved input', () => {
        load(`<editable-form><form><input type="file" name="avatar_img"></form>
            <div class="editable-avatar" data-field="avatar_img"></div></editable-form>`);
        const file = new File(['x'], 'x.png', {type: 'image/png'});
        vi.stubGlobal('DataTransfer', class {
            files = [];
            items = {add: added => this.files.push(added)};
        });
        Object.defineProperty(document.querySelector('[type="file"]'), 'files',
            {value: null, writable: true});
        expect(leave()).toBe(false);
        fireEvent.drop(screen.getByRole('button', {name: 'Choose image'}),
            {dataTransfer: {files: [file]}});
        vi.unstubAllGlobals();
        expect(leave()).toBe(true);
    });

    test('a chosen image is shown even if the placeholder is no svg', async () => {
        load(`<editable-form><form><input type="file" name="avatar_img"></form>
            <div class="editable-avatar" data-field="avatar_img"></div></editable-form>`);
        const placeholder = screen.getByRole('button', {name: 'Choose image'});
        const input = document.querySelector('[type="file"]');
        const opened = vi.spyOn(input, 'click').mockImplementation(() => {});
        fireEvent.keyDown(placeholder, {key: 'Enter'});
        expect(opened).toHaveBeenCalledTimes(1);
        const file = new File(['x'], 'x.png', {type: 'image/png'});
        Object.defineProperty(input, 'files', {value: [file]});
        fireEvent.change(input);
        await vi.waitFor(() => expect(document.querySelector('img.editable-avatar')?.src)
            .toMatch(/^data:image\/png/));
    });
});

// The app lock: the phone's owner gets in, nobody else does, and it never
// locks its owner out for good.
import 'package:flutter_test/flutter_test.dart';
import 'package:relationos/app/app.dart';
import 'package:relationos/core/auth/secret_store.dart';
import 'package:relationos/core/lock/app_lock.dart';
import 'package:material_ui/material_ui.dart';

import 'support.dart';

void main() {
  var now = 1000000;
  late MemorySecretStore store;
  late FakeDeviceAuth auth;
  AppLock lock() => AppLock(store: store, auth: auth, now: () => now);

  setUp(() {
    store = MemorySecretStore();
    auth = FakeDeviceAuth();
  });

  test('turning it on needs the owner, and so does turning it off', () async {
    final l = lock();
    await l.start();
    auth.owner = false;
    expect(await l.set(true), isFalse);
    expect(l.enabled, isFalse);
    auth.owner = true;
    expect(await l.set(true), isTrue);
    expect((l.enabled, l.locked, auth.hidden), (true, false, true));
    auth.owner = false;                          // a borrowed, open phone
    expect(await l.set(false), isFalse);
    expect(l.enabled, isTrue);
  });

  test('it is shut at every start, and stays shut for a stranger', () async {
    store.values['app_lock'] = 'on';
    final l = lock();
    await l.start();
    expect(l.locked, isTrue);
    auth.owner = false;
    await l.unlock();
    expect(l.locked, isTrue);
    auth.owner = true;
    await l.unlock();
    expect(l.locked, isFalse);
  });

  test('a glance away keeps it open, a while away shuts it, a clock set back too', () async {
    store.values['app_lock'] = 'on';
    final l = lock();
    await l.start();
    await l.unlock();
    void away(int ms) {
      l..left()..left();                         // hidden, then paused: one leaving
      now += ms;
      l.returned();
    }

    away(59000);
    expect(l.locked, isFalse);
    away(60000);
    expect(l.locked, isTrue);
    await l.unlock();
    away(-3600000);
    expect(l.locked, isTrue);
    await l.unlock();
    l.returned();                                // resumed without ever leaving
    expect(l.locked, isFalse);
  });

  test('two taps are one question', () async {
    store.values['app_lock'] = 'on';
    final l = lock();
    await l.start();
    await [l.unlock(), l.unlock()].wait;
    expect((auth.asked, l.locked), (1, false));
  });

  Future<AppLock> show(WidgetTester tester) async {
    store.values['app_lock'] = 'on';
    final l = lock();
    await l.start();
    await tester.binding.setSurfaceSize(const Size(430, 1600));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    final app = services(FakeServer(), lock: l, child: const MediaQuery(
        data: MediaQueryData(disableAnimations: true), child: RelationApp()));
    await tester.pumpWidget(app);
    await app.account.start();
    for (var i = 0; i < 6; i++) {
      await tester.pump(const Duration(milliseconds: 200));
    }
    return l;
  }

  testWidgets('nothing of yours shows until it opens, and then where you were', (tester) async {
    auth.owner = false;
    final l = await show(tester);
    expect(find.text('Welcome back'), findsOneWidget);
    expect(find.text('Today'), findsNothing);
    expect(find.byTooltip('Talk to Pip'), findsNothing);
    auth.owner = true;
    await tester.tap(find.text('Open'));
    await tester.pump(const Duration(milliseconds: 300));
    expect(find.text('Welcome back'), findsNothing);
    await tester.tap(find.text('People').last);
    await tester.pump(const Duration(milliseconds: 300));
    expect(find.text('Map'), findsOneWidget);
    // away for an hour and back: shut, asked, and People is still there
    auth.owner = false;
    l.left();
    now += 3600000;
    l.returned();
    await tester.pump(const Duration(milliseconds: 300));
    expect(find.text('Map'), findsNothing);
    auth.owner = true;
    await tester.tap(find.text('Open'));
    await tester.pump(const Duration(milliseconds: 300));
    expect(find.text('Map'), findsOneWidget);
  });

  testWidgets('a phone whose own lock was removed has a way out: sign out', (tester) async {
    auth.secured = false;
    final l = await show(tester);
    expect(find.text('Welcome back'), findsOneWidget);
    await tester.tap(find.text('Sign out instead'));
    await tester.pump(const Duration(milliseconds: 300));
    expect((l.enabled, l.locked), (false, false));
    expect(store.values, isEmpty);
  });
}
